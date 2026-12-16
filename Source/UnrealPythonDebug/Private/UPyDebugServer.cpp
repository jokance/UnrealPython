#include "UPyDebugServer.h"

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

#include "UnrealPythonDebug.h"
#include "UPyDebugDispatcher.h"
#include "Dom/JsonObject.h"
#include "Dom/JsonValue.h"
#include "HAL/PlatformProcess.h"
#include "HAL/PlatformTime.h"
#include "HAL/RunnableThread.h"
#include "Interfaces/IPv4/IPv4Address.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "SocketSubsystem.h"
#include "Sockets.h"

namespace UPyDebugServerInternal
{
	constexpr int32 MaxHeaderBytes = 64 * 1024;
	constexpr int32 MaxBodyBytes = 4 * 1024 * 1024;
	constexpr double ClientReadTimeoutSeconds = 5.0;

	FString SerializeJson(const TSharedRef<FJsonObject>& Obj)
	{
		FString Output;
		TSharedRef<TJsonWriter<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>> Writer =
			TJsonWriterFactory<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>::Create(&Output);
		FJsonSerializer::Serialize(Obj, Writer);
		return Output;
	}

	bool SendAll(FSocket* Socket, const uint8* Data, int32 TotalSize, const TAtomic<bool>& bStopRequested)
	{
		int32 SentTotal = 0;
		const double Deadline = FPlatformTime::Seconds() + 5.0;
		ISocketSubsystem* SocketSubsystem = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM);
		while (SentTotal < TotalSize)
		{
			if (bStopRequested.Load() || FPlatformTime::Seconds() > Deadline)
			{
				return false;
			}
			if (!Socket->Wait(ESocketWaitConditions::WaitForWrite, FTimespan::FromMilliseconds(20)))
			{
				continue;
			}
			int32 BytesSent = 0;
			if (!Socket->Send(Data + SentTotal, TotalSize - SentTotal, BytesSent))
			{
				const ESocketErrors LastError = SocketSubsystem ? SocketSubsystem->GetLastErrorCode() : SE_NO_ERROR;
				if (LastError == SE_EWOULDBLOCK || LastError == SE_TRY_AGAIN || LastError == SE_EINTR)
				{
					continue;
				}
				return false;
			}
			if (BytesSent > 0)
			{
				SentTotal += BytesSent;
			}
			else
			{
				FPlatformProcess::Sleep(0.001f);
			}
		}
		return true;
	}
}

FUPyDebugServer::FUPyDebugServer(
	FUPyDebugDispatcher* InDispatcher,
	const FString& InBindAddress,
	int32 InRequestedPort,
	const FString& InAuthToken,
	const FString& InSessionId)
	: Dispatcher(InDispatcher)
	, BindAddress(InBindAddress.IsEmpty() ? TEXT("127.0.0.1") : InBindAddress)
	, RequestedPort(InRequestedPort)
	, AuthToken(InAuthToken)
	, SessionId(InSessionId)
{
}

FUPyDebugServer::~FUPyDebugServer()
{
	StopServer();
}

bool FUPyDebugServer::Start()
{
	if (bRunning.Load())
	{
		return true;
	}

	if (AuthToken.IsEmpty())
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("Refusing to start UnrealPythonDebug server with an empty authentication token."));
		return false;
	}

	ISocketSubsystem* SocketSubsystem = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM);
	if (!SocketSubsystem)
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("No socket subsystem available for UnrealPythonDebug."));
		return false;
	}

	FIPv4Address IPv4;
	if (!FIPv4Address::Parse(BindAddress, IPv4))
	{
		UE_LOG(LogUnrealPythonDebug, Warning, TEXT("Invalid DebugServerBindAddress '%s', falling back to 127.0.0.1."), *BindAddress);
		IPv4 = FIPv4Address::InternalLoopback;
		BindAddress = TEXT("127.0.0.1");
	}

	ListenSocket = SocketSubsystem->CreateSocket(NAME_Stream, TEXT("UPyDebugListenSocket"), false);
	if (!ListenSocket)
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("Failed to create TCP listen socket."));
		return false;
	}

	ListenSocket->SetReuseAddr(true);
	ListenSocket->SetNonBlocking(true);

	TSharedRef<FInternetAddr> Addr = SocketSubsystem->CreateInternetAddr();
	Addr->SetIp(IPv4.Value);
	Addr->SetPort(RequestedPort);

	if (!ListenSocket->Bind(*Addr))
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("Failed to bind UnrealPythonDebug server on %s:%d."), *BindAddress, RequestedPort);
		SocketSubsystem->DestroySocket(ListenSocket);
		ListenSocket = nullptr;
		return false;
	}

	if (!ListenSocket->Listen(16))
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("Failed to listen on UnrealPythonDebug socket."));
		SocketSubsystem->DestroySocket(ListenSocket);
		ListenSocket = nullptr;
		return false;
	}

	TSharedRef<FInternetAddr> BoundAddr = SocketSubsystem->CreateInternetAddr();
	ListenSocket->GetAddress(*BoundAddr);
	ActualPort = BoundAddr->GetPort();

	bStopRequested.Store(false);
	bRunning.Store(true);
	WorkerThread = FRunnableThread::Create(this, TEXT("UPyDebugServerThread"), 0, TPri_BelowNormal);
	if (!WorkerThread)
	{
		bRunning.Store(false);
		SocketSubsystem->DestroySocket(ListenSocket);
		ListenSocket = nullptr;
		return false;
	}

	return true;
}

void FUPyDebugServer::StopServer()
{
	bStopRequested.Store(true);
	if (WorkerThread)
	{
		WorkerThread->WaitForCompletion();
		delete WorkerThread;
		WorkerThread = nullptr;
	}

	if (ListenSocket)
	{
		if (ISocketSubsystem* SocketSubsystem = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM))
		{
			ListenSocket->Close();
			SocketSubsystem->DestroySocket(ListenSocket);
		}
		ListenSocket = nullptr;
	}

	bRunning.Store(false);
}

void FUPyDebugServer::Stop()
{
	bStopRequested.Store(true);
}

uint32 FUPyDebugServer::Run()
{
	ISocketSubsystem* SocketSubsystem = ISocketSubsystem::Get(PLATFORM_SOCKETSUBSYSTEM);
	while (!bStopRequested.Load())
	{
		bool bHasPending = false;
		if (ListenSocket && ListenSocket->HasPendingConnection(bHasPending) && bHasPending)
		{
			FSocket* ClientSocket = ListenSocket->Accept(TEXT("UPyDebugClientSocket"));
			if (ClientSocket)
			{
				ClientSocket->SetNonBlocking(true);
				ClientSocket->SetNoDelay(true);
				HandleClientConnection(ClientSocket);
				ClientSocket->Close();
				if (SocketSubsystem)
				{
					SocketSubsystem->DestroySocket(ClientSocket);
				}
			}
		}
		else
		{
			FPlatformProcess::Sleep(0.005f);
		}
	}
	return 0;
}

bool FUPyDebugServer::ReadHttpRequest(
	FSocket* ClientSocket,
	FString& OutMethod,
	FString& OutPath,
	TMap<FString, FString>& OutHeaders,
	FString& OutBody)
{
	TArray<uint8> RawBuffer;
	RawBuffer.Reserve(4096);
	uint8 Chunk[4096];

	int32 HeaderEndIndex = INDEX_NONE;
	const double Deadline = FPlatformTime::Seconds() + UPyDebugServerInternal::ClientReadTimeoutSeconds;

	auto FindHeaderEnd = [&RawBuffer]() -> int32
	{
		for (int32 i = 0; i + 3 < RawBuffer.Num(); ++i)
		{
			if (RawBuffer[i] == '\r' && RawBuffer[i + 1] == '\n' && RawBuffer[i + 2] == '\r' && RawBuffer[i + 3] == '\n')
			{
				return i;
			}
		}
		return INDEX_NONE;
	};

	while (HeaderEndIndex == INDEX_NONE)
	{
		if (bStopRequested.Load() || FPlatformTime::Seconds() > Deadline)
		{
			return false;
		}
		if (!ClientSocket->Wait(ESocketWaitConditions::WaitForRead, FTimespan::FromMilliseconds(20)))
		{
			continue;
		}

		int32 BytesRead = 0;
		if (!ClientSocket->Recv(Chunk, sizeof(Chunk), BytesRead))
		{
			return false;
		}
		if (BytesRead <= 0)
		{
			FPlatformProcess::Sleep(0.001f);
			continue;
		}
		RawBuffer.Append(Chunk, BytesRead);
		if (RawBuffer.Num() > UPyDebugServerInternal::MaxHeaderBytes + UPyDebugServerInternal::MaxBodyBytes)
		{
			return false;
		}
		HeaderEndIndex = FindHeaderEnd();
		if (HeaderEndIndex == INDEX_NONE && RawBuffer.Num() > UPyDebugServerInternal::MaxHeaderBytes)
		{
			return false;
		}
	}

	FUTF8ToTCHAR HeaderConverter(reinterpret_cast<const ANSICHAR*>(RawBuffer.GetData()), HeaderEndIndex);
	const FString HeaderBlock(HeaderConverter.Length(), HeaderConverter.Get());

	TArray<FString> Lines;
	HeaderBlock.ParseIntoArray(Lines, TEXT("\r\n"), true);
	if (Lines.IsEmpty())
	{
		return false;
	}

	TArray<FString> RequestLineParts;
	Lines[0].ParseIntoArrayWS(RequestLineParts);
	if (RequestLineParts.Num() < 2)
	{
		return false;
	}
	OutMethod = RequestLineParts[0].ToUpper();
	OutPath = RequestLineParts[1];

	int32 ContentLength = 0;
	for (int32 i = 1; i < Lines.Num(); ++i)
	{
		FString Key;
		FString Value;
		if (Lines[i].Split(TEXT(":"), &Key, &Value))
		{
			Key = Key.TrimStartAndEnd().ToLower();
			Value = Value.TrimStartAndEnd();
			OutHeaders.Add(Key, Value);
			if (Key == TEXT("content-length"))
			{
				ContentLength = FCString::Atoi(*Value);
			}
		}
	}

	if (ContentLength < 0 || ContentLength > UPyDebugServerInternal::MaxBodyBytes)
	{
		return false;
	}

	const int32 BodyStart = HeaderEndIndex + 4;
	const int32 TotalExpected = BodyStart + ContentLength;
	while (RawBuffer.Num() < TotalExpected)
	{
		if (bStopRequested.Load() || FPlatformTime::Seconds() > Deadline)
		{
			return false;
		}
		if (!ClientSocket->Wait(ESocketWaitConditions::WaitForRead, FTimespan::FromMilliseconds(20)))
		{
			continue;
		}

		int32 BytesRead = 0;
		const int32 Remaining = TotalExpected - RawBuffer.Num();
		const int32 ToRead = FMath::Min<int32>(Remaining, sizeof(Chunk));
		if (!ClientSocket->Recv(Chunk, ToRead, BytesRead))
		{
			return false;
		}
		if (BytesRead <= 0)
		{
			FPlatformProcess::Sleep(0.001f);
			continue;
		}
		RawBuffer.Append(Chunk, BytesRead);
	}

	if (ContentLength > 0)
	{
		FUTF8ToTCHAR BodyConverter(reinterpret_cast<const ANSICHAR*>(RawBuffer.GetData() + BodyStart), ContentLength);
		OutBody = FString(BodyConverter.Length(), BodyConverter.Get());
	}
	else
	{
		OutBody.Empty();
	}

	return true;
}

void FUPyDebugServer::SendHttpResponse(FSocket* ClientSocket, int32 StatusCode, const FString& StatusText, const FString& JsonBody)
{
	FTCHARToUTF8 BodyUtf8(*JsonBody);
	const int32 BodyLength = BodyUtf8.Length();

	const FString Header = FString::Printf(
		TEXT("HTTP/1.1 %d %s\r\n")
		TEXT("Content-Type: application/json; charset=utf-8\r\n")
		TEXT("Content-Length: %d\r\n")
		TEXT("Connection: close\r\n\r\n"),
		StatusCode,
		*StatusText,
		BodyLength);

	if (bStopRequested.Load())
	{
		return;
	}

	FTCHARToUTF8 HeaderUtf8(*Header);
	if (!UPyDebugServerInternal::SendAll(ClientSocket, reinterpret_cast<const uint8*>(HeaderUtf8.Get()), HeaderUtf8.Length(), bStopRequested))
	{
		return;
	}
	if (BodyLength > 0)
	{
		UPyDebugServerInternal::SendAll(ClientSocket, reinterpret_cast<const uint8*>(BodyUtf8.Get()), BodyLength, bStopRequested);
	}
}

bool FUPyDebugServer::IsAuthorized(const TMap<FString, FString>& Headers) const
{
	if (AuthToken.IsEmpty())
	{
		return false;
	}
	const FString* AuthHeader = Headers.Find(TEXT("authorization"));
	if (!AuthHeader)
	{
		return false;
	}
	const FString Expected = TEXT("Bearer ") + AuthToken;
	return AuthHeader->Equals(Expected, ESearchCase::CaseSensitive);
}

void FUPyDebugServer::HandleClientConnection(FSocket* ClientSocket)
{
	FString Method;
	FString Path;
	TMap<FString, FString> Headers;
	FString Body;

	if (!ReadHttpRequest(ClientSocket, Method, Path, Headers, Body))
	{
		if (!bStopRequested.Load())
		{
			SendHttpResponse(ClientSocket, 400, TEXT("Bad Request"), TEXT("{\"error\":\"Malformed HTTP request\"}"));
		}
		return;
	}

	if (!IsAuthorized(Headers))
	{
		SendHttpResponse(ClientSocket, 401, TEXT("Unauthorized"), TEXT("{\"error\":\"Unauthorized\"}"));
		return;
	}

	if (Method == TEXT("GET") && Path == TEXT("/health"))
	{
		TSharedRef<FJsonObject> Health = MakeShared<FJsonObject>();
		Health->SetBoolField(TEXT("ok"), true);
		Health->SetStringField(TEXT("session_id"), SessionId);
		Health->SetNumberField(TEXT("pid"), static_cast<double>(FPlatformProcess::GetCurrentProcessId()));
		Health->SetNumberField(TEXT("port"), ActualPort);
		SendHttpResponse(ClientSocket, 200, TEXT("OK"), UPyDebugServerInternal::SerializeJson(Health));
		return;
	}

	if (Method == TEXT("POST") && Path == TEXT("/rpc"))
	{
		const FString ResponseJson = HandleRpcBody(Body);
		SendHttpResponse(ClientSocket, 200, TEXT("OK"), ResponseJson);
		return;
	}

	SendHttpResponse(ClientSocket, 404, TEXT("Not Found"), TEXT("{\"error\":\"Not found\"}"));
}

FString FUPyDebugServer::HandleRpcBody(const FString& Body)
{
	TSharedRef<FJsonObject> Envelope = MakeShared<FJsonObject>();
	Envelope->SetStringField(TEXT("jsonrpc"), TEXT("2.0"));

	TSharedPtr<FJsonObject> RequestObj;
	TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(Body);
	if (!FJsonSerializer::Deserialize(Reader, RequestObj) || !RequestObj.IsValid())
	{
		Envelope->SetField(TEXT("id"), MakeShared<FJsonValueNull>());
		TSharedRef<FJsonObject> ErrObj = MakeShared<FJsonObject>();
		ErrObj->SetNumberField(TEXT("code"), -32700);
		ErrObj->SetStringField(TEXT("message"), TEXT("Parse error: invalid JSON."));
		Envelope->SetObjectField(TEXT("error"), ErrObj);
		return UPyDebugServerInternal::SerializeJson(Envelope);
	}

	if (TSharedPtr<FJsonValue> IdField = RequestObj->TryGetField(TEXT("id")))
	{
		Envelope->SetField(TEXT("id"), IdField);
	}
	else
	{
		Envelope->SetField(TEXT("id"), MakeShared<FJsonValueNull>());
	}

	FString RpcMethod;
	if (!RequestObj->TryGetStringField(TEXT("method"), RpcMethod) || RpcMethod.IsEmpty())
	{
		TSharedRef<FJsonObject> ErrObj = MakeShared<FJsonObject>();
		ErrObj->SetNumberField(TEXT("code"), -32600);
		ErrObj->SetStringField(TEXT("message"), TEXT("Invalid Request: missing 'method'."));
		Envelope->SetObjectField(TEXT("error"), ErrObj);
		return UPyDebugServerInternal::SerializeJson(Envelope);
	}

	TSharedPtr<FJsonObject> Params;
	const TSharedPtr<FJsonObject>* ParamsPtr = nullptr;
	if (RequestObj->TryGetObjectField(TEXT("params"), ParamsPtr) && ParamsPtr)
	{
		Params = *ParamsPtr;
	}
	else
	{
		Params = MakeShared<FJsonObject>();
	}

	double TimeoutSeconds = 15.0;
	Params->TryGetNumberField(TEXT("timeout_sec"), TimeoutSeconds);

	const FUPyDebugRpcResponse RpcResult = Dispatcher->ExecuteOnGameThread(RpcMethod, Params, TimeoutSeconds);
	if (RpcResult.bSuccess)
	{
		Envelope->SetObjectField(TEXT("result"), RpcResult.Result.IsValid() ? RpcResult.Result.ToSharedRef() : MakeShared<FJsonObject>());
	}
	else
	{
		TSharedRef<FJsonObject> ErrObj = MakeShared<FJsonObject>();
		ErrObj->SetNumberField(TEXT("code"), RpcResult.ErrorCode != 0 ? RpcResult.ErrorCode : -32000);
		ErrObj->SetStringField(TEXT("message"), RpcResult.ErrorMessage);
		if (!RpcResult.ErrorHint.IsEmpty())
		{
			TSharedRef<FJsonObject> DataObj = MakeShared<FJsonObject>();
			DataObj->SetStringField(TEXT("hint"), RpcResult.ErrorHint);
			ErrObj->SetObjectField(TEXT("data"), DataObj);
		}
		Envelope->SetObjectField(TEXT("error"), ErrObj);
	}

	return UPyDebugServerInternal::SerializeJson(Envelope);
}

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
