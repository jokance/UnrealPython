#pragma once

#include "CoreMinimal.h"
#include "Modules/ModuleManager.h"

DECLARE_LOG_CATEGORY_EXTERN(LogUnrealPythonDebug, Log, All);

class FUnrealPythonDebugModule : public IModuleInterface
{
public:
	virtual void StartupModule() override;
	virtual void ShutdownModule() override;

	static FUnrealPythonDebugModule& Get();
	static bool IsAvailable();

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
	int32 GetListenPort() const;
	FString GetBindAddress() const;
	FString GetSessionId() const;
	FString GetSessionFilePath() const;
	bool IsServerRunning() const;
#endif

private:
#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
	void StartDebugBridge();
	void StopDebugBridge();
	void WriteSessionDiscoveryFile();
	void RemoveSessionDiscoveryFile();
	void ResolveConfiguration(bool& OutEnabled, FString& OutBindAddress, int32& OutPort, FString& OutToken) const;

	TUniquePtr<class FUPyDebugLogCapture> LogCapture;
	TUniquePtr<class FUPyDebugDispatcher> Dispatcher;
	TUniquePtr<class FUPyDebugServer> Server;

	FString SessionId;
	FString BindAddress;
	FString AuthToken;
	FString SessionFilePath;
	int32 ListenPort = 0;
#endif
};
