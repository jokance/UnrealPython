
#include "PyGameFramework/UPyTimerManager.h"
#include "Core/UPyGIL.h"
#include "Utils/UPyUtil.h"

TMap<int32, FTSTicker::FDelegateHandle> UUPyTimerManager::ActiveTimers;
int32 UUPyTimerManager::NextTimerId = 1;

int32 UUPyTimerManager::SetTimer(float Rate)
{
	return SetTimerInternal(Rate, true);
}

int32 UUPyTimerManager::SetOnceTimer(float Delay)
{
	return SetTimerInternal(Delay, false);
}

int32 UUPyTimerManager::SetTimerInternal(float Rate, bool bLoop)
{
	if (!FMath::IsFinite(Rate) || Rate < 0.0f)
	{
		UE_LOG(LogUnrealPython, Warning, TEXT("UUPyTimerManager::SetTimer - Rate must be finite and non-negative"));
		return 0;
	}
	
	int32 TimerId = NextTimerId++;
	
	// Register with ticker using the rate as the delay
	FTSTicker::FDelegateHandle TickerHandle = FTSTicker::GetCoreTicker().AddTicker(
		FTickerDelegate::CreateLambda([bLoop, TimerId](float DeltaTime) -> bool
		{
			// Call Python unreal_timer.on_timer(handle)
			const bool bCallbackSucceeded = OnTimerCallback(TimerId);

			if (!bCallbackSucceeded || !bLoop || !ActiveTimers.Contains(TimerId))
			{
				ActiveTimers.Remove(TimerId);
				return false;
			}
			
			return true;  // Continue for looping timers
		}),
		Rate  // Delay time in seconds
	);
	
	ActiveTimers.Add(TimerId, TickerHandle);
	
	UE_LOG(LogUnrealPython, Verbose, TEXT("UUPyTimerManager: Created timer %u (rate=%.3f, loop=%d)"), TimerId, Rate, bLoop);
	
	return TimerId;
}

bool UUPyTimerManager::OnTimerCallback(int32 Handle)
{
	if (!Py_IsInitialized())
	{
		return false;
	}

	FUPyScopedGIL GIL;
	
	// Look up the current callback so rebinding unreal_timer.on_timer takes effect immediately.
	const FUPyObjectPtr Module = FUPyObjectPtr::StealReference(PyImport_ImportModule("unreal_timer"));
	const FUPyObjectPtr Result = FUPyObjectPtr::StealReference(
		Module ? PyObject_CallMethod(Module, "on_timer", "i", Handle) : nullptr);
	if (!Result)
	{
		UPyUtil::LogPythonError();
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to call unreal_timer.on_timer (handle=%d)"), Handle);
		return false;
	}

	return true;
}

void UUPyTimerManager::ClearTimer(int32 Handle)
{
	if (Handle == 0)
	{
		return;
	}
	
	FTSTicker::FDelegateHandle* TickerHandle = ActiveTimers.Find(Handle);
	if (TickerHandle)
	{
		if (TickerHandle->IsValid())
		{
			FTSTicker::GetCoreTicker().RemoveTicker(*TickerHandle);
		}
		
		ActiveTimers.Remove(Handle);
		
		UE_LOG(LogUnrealPython, Verbose, TEXT("UUPyTimerManager: Cleared timer %u"), Handle);
	}
}

void UUPyTimerManager::ClearAllTimers()
{
	for (auto& Pair : ActiveTimers)
	{
		if (Pair.Value.IsValid())
		{
			FTSTicker::GetCoreTicker().RemoveTicker(Pair.Value);
		}
	}
	
	ActiveTimers.Empty();
	
	UE_LOG(LogUnrealPython, Verbose, TEXT("UUPyTimerManager: Cleared all timers"));
}

void UUPyTimerManager::Shutdown()
{
	ClearAllTimers();
	NextTimerId = 1;
}
