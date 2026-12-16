#pragma once

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "CoreMinimal.h"
#include "UPyDebugDispatcher.h"

class FUPyDebugPythonTools
{
public:
	static bool EnsureAgentInstalled();
	static void OnFrameTick(float DeltaTime);
	static bool ConsumePendingPauseRequest();

	static FUPyDebugRpcResponse HandleInspectMemory(const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandlePythonRpc(const FString& Method, const TSharedPtr<FJsonObject>& Params);
};

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
