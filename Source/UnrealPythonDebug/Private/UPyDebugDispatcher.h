#pragma once

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "CoreMinimal.h"
#include "Containers/Queue.h"
#include "Containers/Ticker.h"
#include "Dom/JsonObject.h"
#include "HAL/CriticalSection.h"
#include "HAL/Event.h"
#include "Templates/Atomic.h"

class FUPyDebugLogCapture;
class UWorld;

struct FUPyDebugRpcResponse
{
	bool bSuccess = false;
	int32 ErrorCode = 0;
	FString ErrorMessage;
	FString ErrorHint;
	TSharedPtr<FJsonObject> Result;
};

struct FUPyDebugPendingRequest
{
	FString Method;
	TSharedPtr<FJsonObject> Params;
	FUPyDebugRpcResponse Response;
	TSharedPtr<FEvent, ESPMode::ThreadSafe> CompletionEvent;
	TAtomic<bool> bTimedOut{ false };
};

class FUPyDebugDispatcher
{
public:
	explicit FUPyDebugDispatcher(FUPyDebugLogCapture* InLogCapture);
	~FUPyDebugDispatcher();

	void Start();
	void Stop();

	/** Called from worker thread. Blocks until GameThread finishes or TimeoutSeconds elapses. */
	FUPyDebugRpcResponse ExecuteOnGameThread(const FString& Method, const TSharedPtr<FJsonObject>& Params, double TimeoutSeconds = 15.0);

	/** Schedule N unpaused frames and then automatically re-pause the target world. */
	void RequestStepFrames(UWorld* TargetWorld, int32 NumFrames);

	FUPyDebugLogCapture* GetLogCapture() const { return LogCapture; }

private:
	bool Tick(float DeltaTime);
	FUPyDebugRpcResponse DispatchMethod(const FString& Method, const TSharedPtr<FJsonObject>& Params);
	void UpdateStepFrames();
	void CheckPythonSoftBreakpointPause();

	FUPyDebugLogCapture* LogCapture = nullptr;
	FCriticalSection QueueMutex;
	TQueue<TSharedPtr<FUPyDebugPendingRequest>, EQueueMode::Mpsc> RequestQueue;
	FTSTicker::FDelegateHandle TickerHandle;
	TAtomic<bool> bRunning{ false };

	TWeakObjectPtr<UWorld> StepWorld;
	int32 RemainingStepFrames = 0;
	bool bPythonHooksInstalled = false;
};

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
