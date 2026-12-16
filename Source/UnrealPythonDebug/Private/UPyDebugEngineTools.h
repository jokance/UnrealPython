#pragma once

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "CoreMinimal.h"
#include "UPyDebugDispatcher.h"

class UWorld;

class FUPyDebugEngineTools
{
public:
	static UWorld* ResolveWorld(const FString& WorldId, FString* OutResolvedId = nullptr);

	static FUPyDebugRpcResponse HandleRuntimeStatus(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleRuntimeControl(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleLogQuery(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleConsoleExec(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleWorldQueryActors(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleActorInspect(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleActorSetProperty(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleActorTeleport(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleUIInspectWidgets(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleUISetText(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleViewportCapture(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleInputSimulate(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
	static FUPyDebugRpcResponse HandleNetInspectReplication(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params);
};

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
