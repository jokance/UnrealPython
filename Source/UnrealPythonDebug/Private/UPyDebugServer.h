#pragma once

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "CoreMinimal.h"
#include "HAL/Runnable.h"
#include "Templates/Atomic.h"

class FRunnableThread;
class FSocket;
class FUPyDebugDispatcher;

class FUPyDebugServer : public FRunnable
{
public:
	FUPyDebugServer(FUPyDebugDispatcher* InDispatcher, const FString& InBindAddress, int32 InRequestedPort, const FString& InAuthToken, const FString& InSessionId);
	virtual ~FUPyDebugServer() override;

	bool Start();
	void StopServer();

	int32 GetActualPort() const { return ActualPort; }
	bool IsRunning() const { return bRunning.Load(); }

	// FRunnable interface
	virtual uint32 Run() override;
	virtual void Stop() override;

private:
	void HandleClientConnection(FSocket* ClientSocket);
	bool ReadHttpRequest(FSocket* ClientSocket, FString& OutMethod, FString& OutPath, TMap<FString, FString>& OutHeaders, FString& OutBody);
	void SendHttpResponse(FSocket* ClientSocket, int32 StatusCode, const FString& StatusText, const FString& JsonBody);
	bool IsAuthorized(const TMap<FString, FString>& Headers) const;
	FString HandleRpcBody(const FString& Body);

	FUPyDebugDispatcher* Dispatcher = nullptr;
	FString BindAddress;
	int32 RequestedPort = 0;
	int32 ActualPort = 0;
	FString AuthToken;
	FString SessionId;

	FSocket* ListenSocket = nullptr;
	FRunnableThread* WorkerThread = nullptr;
	TAtomic<bool> bRunning{ false };
	TAtomic<bool> bStopRequested{ false };
};

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
