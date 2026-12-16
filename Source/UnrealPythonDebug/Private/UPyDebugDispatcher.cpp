#include "UPyDebugDispatcher.h"

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "UnrealPythonDebug.h"
#include "UPyDebugEngineTools.h"
#include "UPyDebugPythonTools.h"
#include "Engine/World.h"
#include "HAL/PlatformProcess.h"
#include "HAL/PlatformTime.h"
#include "Misc/ScopeLock.h"
#include "Kismet/GameplayStatics.h"
#include "ProfilingDebugging/CpuProfilerTrace.h"

FUPyDebugDispatcher::FUPyDebugDispatcher(FUPyDebugLogCapture* InLogCapture)
	: LogCapture(InLogCapture)
{
}

FUPyDebugDispatcher::~FUPyDebugDispatcher()
{
	Stop();
}

void FUPyDebugDispatcher::Start()
{
	{
		FScopeLock Lock(&QueueMutex);
		if (bRunning.Load())
		{
			return;
		}
		bRunning.Store(true);
	}
	TickerHandle = FTSTicker::GetCoreTicker().AddTicker(
		FTickerDelegate::CreateRaw(this, &FUPyDebugDispatcher::Tick),
		0.0f);
}

void FUPyDebugDispatcher::Stop()
{
	TArray<TSharedPtr<FUPyDebugPendingRequest>> ToCancel;
	{
		FScopeLock Lock(&QueueMutex);
		if (!bRunning.Load())
		{
			return;
		}
		bRunning.Store(false);

		TSharedPtr<FUPyDebugPendingRequest> Pending;
		while (RequestQueue.Dequeue(Pending))
		{
			if (Pending.IsValid())
			{
				ToCancel.Add(MoveTemp(Pending));
			}
		}
	}

	if (TickerHandle.IsValid())
	{
		FTSTicker::GetCoreTicker().RemoveTicker(TickerHandle);
		TickerHandle.Reset();
	}

	for (const TSharedPtr<FUPyDebugPendingRequest>& Pending : ToCancel)
	{
		if (!Pending->bTimedOut.Load())
		{
			Pending->Response.bSuccess = false;
			Pending->Response.ErrorCode = -32000;
			Pending->Response.ErrorMessage = TEXT("Debug bridge is shutting down.");
			if (Pending->CompletionEvent.IsValid())
			{
				Pending->CompletionEvent->Trigger();
			}
		}
	}
}

FUPyDebugRpcResponse FUPyDebugDispatcher::ExecuteOnGameThread(
	const FString& Method,
	const TSharedPtr<FJsonObject>& Params,
	double TimeoutSeconds)
{
	FUPyDebugRpcResponse Result;
	if (!bRunning.Load())
	{
		Result.ErrorCode = -32000;
		Result.ErrorMessage = TEXT("Debug dispatcher is not running.");
		return Result;
	}

	if (IsInGameThread())
	{
		return DispatchMethod(Method, Params);
	}

	TSharedPtr<FUPyDebugPendingRequest> Req = MakeShared<FUPyDebugPendingRequest>();
	Req->Method = Method;
	Req->Params = Params.IsValid() ? Params : MakeShared<FJsonObject>();
	Req->CompletionEvent = TSharedPtr<FEvent, ESPMode::ThreadSafe>(
		FPlatformProcess::GetSynchEventFromPool(true),
		[](FEvent* Evt)
		{
			if (Evt)
			{
				FPlatformProcess::ReturnSynchEventToPool(Evt);
			}
		});

	{
		FScopeLock Lock(&QueueMutex);
		if (!bRunning.Load())
		{
			Result.ErrorCode = -32000;
			Result.ErrorMessage = TEXT("Debug dispatcher is not running.");
			return Result;
		}
		RequestQueue.Enqueue(Req);
	}

	const uint32 WaitMs = static_cast<uint32>(FMath::Clamp(TimeoutSeconds, 0.5, 120.0) * 1000.0);
	const bool bSignaled = Req->CompletionEvent->Wait(WaitMs);
	if (!bSignaled)
	{
		Req->bTimedOut.Store(true);
		Result.bSuccess = false;
		Result.ErrorCode = -32001;
		Result.ErrorMessage = FString::Printf(TEXT("RPC '%s' timed out waiting for GameThread (%.1fs)."), *Method, TimeoutSeconds);
		Result.ErrorHint = TEXT("GameThread may be blocked or paused in a native breakpoint. Try checking runtime_get_status or increasing timeout.");
		return Result;
	}

	Result = MoveTemp(Req->Response);
	return Result;
}

void FUPyDebugDispatcher::RequestStepFrames(UWorld* TargetWorld, int32 NumFrames)
{
	if (!TargetWorld || NumFrames <= 0)
	{
		return;
	}
	StepWorld = TargetWorld;
	RemainingStepFrames = NumFrames;
	UGameplayStatics::SetGamePaused(TargetWorld, false);
}

bool FUPyDebugDispatcher::Tick(float DeltaTime)
{
	if (!bRunning.Load())
	{
		return false;
	}

	if (!bPythonHooksInstalled)
	{
		bPythonHooksInstalled = FUPyDebugPythonTools::EnsureAgentInstalled();
	}

	UpdateStepFrames();
	FUPyDebugPythonTools::OnFrameTick(DeltaTime);
	CheckPythonSoftBreakpointPause();

	const double StartTime = FPlatformTime::Seconds();
	constexpr double BudgetSeconds = 0.008; // 8ms soft budget per frame; always process at least 1 request.
	int32 Processed = 0;

	while (true)
	{
		TSharedPtr<FUPyDebugPendingRequest> Req;
		{
			FScopeLock Lock(&QueueMutex);
			if (!bRunning.Load() || !RequestQueue.Dequeue(Req))
			{
				break;
			}
		}
		if (!Req.IsValid())
		{
			continue;
		}

		if (Req->bTimedOut.Load())
		{
			continue;
		}

		Req->Response = DispatchMethod(Req->Method, Req->Params);

		if (Req->CompletionEvent.IsValid())
		{
			Req->CompletionEvent->Trigger();
		}

		++Processed;
		if (Processed >= 1 && (FPlatformTime::Seconds() - StartTime) >= BudgetSeconds)
		{
			break;
		}
	}

	return true;
}

void FUPyDebugDispatcher::UpdateStepFrames()
{
	if (RemainingStepFrames <= 0)
	{
		return;
	}

	--RemainingStepFrames;
	if (RemainingStepFrames == 0)
	{
		if (UWorld* World = StepWorld.Get())
		{
			UGameplayStatics::SetGamePaused(World, true);
		}
		StepWorld.Reset();
	}
}

void FUPyDebugDispatcher::CheckPythonSoftBreakpointPause()
{
	if (FUPyDebugPythonTools::ConsumePendingPauseRequest())
	{
		if (UWorld* TargetWorld = FUPyDebugEngineTools::ResolveWorld(FString()))
		{
			UGameplayStatics::SetGamePaused(TargetWorld, true);
		}
	}
}

FUPyDebugRpcResponse FUPyDebugDispatcher::DispatchMethod(const FString& Method, const TSharedPtr<FJsonObject>& Params)
{
	const TSharedPtr<FJsonObject> SafeParams = Params.IsValid() ? Params : MakeShared<FJsonObject>();

	if (Method == TEXT("runtime.status"))
	{
		return FUPyDebugEngineTools::HandleRuntimeStatus(this, SafeParams);
	}
	if (Method == TEXT("runtime.control"))
	{
		return FUPyDebugEngineTools::HandleRuntimeControl(this, SafeParams);
	}
	if (Method == TEXT("log.query"))
	{
		return FUPyDebugEngineTools::HandleLogQuery(this, SafeParams);
	}
	if (Method == TEXT("console.exec"))
	{
		return FUPyDebugEngineTools::HandleConsoleExec(this, SafeParams);
	}
	if (Method == TEXT("world.query_actors"))
	{
		return FUPyDebugEngineTools::HandleWorldQueryActors(this, SafeParams);
	}
	if (Method == TEXT("actor.inspect"))
	{
		return FUPyDebugEngineTools::HandleActorInspect(this, SafeParams);
	}
	if (Method == TEXT("actor.set_property"))
	{
		return FUPyDebugEngineTools::HandleActorSetProperty(this, SafeParams);
	}
	if (Method == TEXT("actor.teleport"))
	{
		return FUPyDebugEngineTools::HandleActorTeleport(this, SafeParams);
	}
	if (Method == TEXT("ui.inspect_widgets"))
	{
		return FUPyDebugEngineTools::HandleUIInspectWidgets(this, SafeParams);
	}
	if (Method == TEXT("ui.set_text"))
	{
		return FUPyDebugEngineTools::HandleUISetText(this, SafeParams);
	}
	if (Method == TEXT("viewport.capture"))
	{
		return FUPyDebugEngineTools::HandleViewportCapture(this, SafeParams);
	}
	if (Method == TEXT("input.simulate"))
	{
		return FUPyDebugEngineTools::HandleInputSimulate(this, SafeParams);
	}
	if (Method == TEXT("net.inspect_replication"))
	{
		return FUPyDebugEngineTools::HandleNetInspectReplication(this, SafeParams);
	}
	if (Method == TEXT("python.inspect_memory"))
	{
		return FUPyDebugPythonTools::HandleInspectMemory(SafeParams);
	}
	if (Method.StartsWith(TEXT("python.")))
	{
		return FUPyDebugPythonTools::HandlePythonRpc(Method, SafeParams);
	}

	FUPyDebugRpcResponse NotFound;
	NotFound.bSuccess = false;
	NotFound.ErrorCode = -32601;
	NotFound.ErrorMessage = FString::Printf(TEXT("Unknown RPC method: %s"), *Method);
	return NotFound;
}

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
