#include "UnrealPythonDebug.h"

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
#include "UPyDebugDispatcher.h"
#include "UPyDebugLogCapture.h"
#include "UPyDebugServer.h"
#include "UPySettings.h"
#include "Dom/JsonObject.h"
#include "HAL/FileManager.h"
#include "HAL/PlatformProcess.h"
#include "Misc/App.h"
#include "Misc/CommandLine.h"
#include "Misc/CoreDelegates.h"
#include "Misc/DateTime.h"
#include "Misc/FileHelper.h"
#include "Misc/Guid.h"
#include "Misc/Parse.h"
#include "Misc/Paths.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#endif

DEFINE_LOG_CATEGORY(LogUnrealPythonDebug);

void FUnrealPythonDebugModule::StartupModule()
{
#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
	if (IsRunningCommandlet())
	{
		UE_LOG(LogUnrealPythonDebug, Log, TEXT("Skipping UnrealPythonDebug server while running a commandlet."));
		return;
	}

	StartDebugBridge();
	FCoreDelegates::OnPreExit.AddRaw(this, &FUnrealPythonDebugModule::StopDebugBridge);
#endif
}

void FUnrealPythonDebugModule::ShutdownModule()
{
#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
	FCoreDelegates::OnPreExit.RemoveAll(this);
	StopDebugBridge();
#endif
}

FUnrealPythonDebugModule& FUnrealPythonDebugModule::Get()
{
	return FModuleManager::LoadModuleChecked<FUnrealPythonDebugModule>("UnrealPythonDebug");
}

bool FUnrealPythonDebugModule::IsAvailable()
{
	return FModuleManager::Get().IsModuleLoaded("UnrealPythonDebug");
}

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

int32 FUnrealPythonDebugModule::GetListenPort() const
{
	return ListenPort;
}

FString FUnrealPythonDebugModule::GetBindAddress() const
{
	return BindAddress;
}

FString FUnrealPythonDebugModule::GetSessionId() const
{
	return SessionId;
}

FString FUnrealPythonDebugModule::GetSessionFilePath() const
{
	return SessionFilePath;
}

bool FUnrealPythonDebugModule::IsServerRunning() const
{
	return Server.IsValid() && Server->IsRunning();
}

void FUnrealPythonDebugModule::ResolveConfiguration(bool& OutEnabled, FString& OutBindAddress, int32& OutPort, FString& OutToken) const
{
	const UUPySettings* Settings = GetDefault<UUPySettings>();
	OutEnabled = Settings ? Settings->bEnableDebugServer : true;
	OutBindAddress = (Settings && !Settings->DebugServerBindAddress.IsEmpty()) ? Settings->DebugServerBindAddress : TEXT("127.0.0.1");
	OutPort = Settings ? Settings->DebugServerPort : 0;
	OutToken = FGuid::NewGuid().ToString(EGuidFormats::DigitsLower) + FGuid::NewGuid().ToString(EGuidFormats::DigitsLower);

	const TCHAR* CmdLine = FCommandLine::Get();
	if (FParse::Param(CmdLine, TEXT("UPyDebug")))
	{
		OutEnabled = true;
	}
	if (FParse::Param(CmdLine, TEXT("NoUPyDebug")))
	{
		OutEnabled = false;
	}
	FParse::Value(CmdLine, TEXT("UPyDebugHost="), OutBindAddress);
	FParse::Value(CmdLine, TEXT("UPyDebugPort="), OutPort);

	if (const TCHAR* TokenArg = FCString::Stristr(CmdLine, TEXT("UPyDebugToken=")))
	{
		const TCHAR* AfterEquals = TokenArg + FCString::Strlen(TEXT("UPyDebugToken="));
		FString OverrideToken;
		const bool bHasAdjacentValue = AfterEquals && *AfterEquals != TEXT('\0') && !FChar::IsWhitespace(*AfterEquals);
		if (bHasAdjacentValue && FParse::Value(TokenArg, TEXT("UPyDebugToken="), OverrideToken))
		{
			OverrideToken = OverrideToken.TrimStartAndEnd();
		}
		if (!OverrideToken.IsEmpty())
		{
			OutToken = OverrideToken;
		}
		else
		{
			UE_LOG(LogUnrealPythonDebug, Warning, TEXT("Ignoring empty -UPyDebugToken= override; keeping generated authentication token."));
		}
	}
}

void FUnrealPythonDebugModule::StartDebugBridge()
{
	if (Server.IsValid())
	{
		return;
	}

	bool bEnabled = true;
	int32 RequestedPort = 0;
	ResolveConfiguration(bEnabled, BindAddress, RequestedPort, AuthToken);
	if (!bEnabled)
	{
		UE_LOG(LogUnrealPythonDebug, Log, TEXT("UnrealPythonDebug server disabled by configuration/command line."));
		return;
	}

	const uint32 Pid = FPlatformProcess::GetCurrentProcessId();
	SessionId = FString::Printf(TEXT("upy-%u-%s"), Pid, *FGuid::NewGuid().ToString(EGuidFormats::DigitsLower).Left(8));

	LogCapture = MakeUnique<FUPyDebugLogCapture>(5000);
	LogCapture->Register();

	Dispatcher = MakeUnique<FUPyDebugDispatcher>(LogCapture.Get());
	Dispatcher->Start();

	Server = MakeUnique<FUPyDebugServer>(Dispatcher.Get(), BindAddress, RequestedPort, AuthToken, SessionId);
	if (!Server->Start())
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("Failed to start UnrealPythonDebug server."));
		StopDebugBridge();
		return;
	}

	ListenPort = Server->GetActualPort();
	WriteSessionDiscoveryFile();

	const bool bLogToken =
#if PLATFORM_ANDROID || PLATFORM_IOS
		true;
#else
		FParse::Param(FCommandLine::Get(), TEXT("UPyDebugLogToken"));
#endif
	if (bLogToken)
	{
		UE_LOG(LogUnrealPythonDebug, Display, TEXT("UPY_DEBUG_READY host=%s port=%d token=%s session=%s pid=%u"),
			*BindAddress, ListenPort, *AuthToken, *SessionId, FPlatformProcess::GetCurrentProcessId());
	}
	else
	{
		UE_LOG(LogUnrealPythonDebug, Log, TEXT("UnrealPythonDebug server listening on %s:%d (session=%s)."), *BindAddress, ListenPort, *SessionId);
	}
}

void FUnrealPythonDebugModule::StopDebugBridge()
{
	RemoveSessionDiscoveryFile();

	if (Server.IsValid())
	{
		Server->Stop();
	}
	if (Dispatcher.IsValid())
	{
		Dispatcher->Stop();
	}
	if (Server.IsValid())
	{
		Server->StopServer();
		Server.Reset();
	}
	if (Dispatcher.IsValid())
	{
		Dispatcher.Reset();
	}
	if (LogCapture.IsValid())
	{
		LogCapture->Unregister();
		LogCapture.Reset();
	}
	ListenPort = 0;
}

void FUnrealPythonDebugModule::WriteSessionDiscoveryFile()
{
	const FString DebugDir = FPaths::Combine(FPaths::ProjectSavedDir(), TEXT("UnrealPythonDebug"));
	IFileManager::Get().MakeDirectory(*DebugDir, true);

	const uint32 Pid = FPlatformProcess::GetCurrentProcessId();
	SessionFilePath = FPaths::ConvertRelativePathToFull(FPaths::Combine(DebugDir, FString::Printf(TEXT("session_%u.json"), Pid)));

	TSharedRef<FJsonObject> Info = MakeShared<FJsonObject>();
	Info->SetStringField(TEXT("session_id"), SessionId);
	Info->SetNumberField(TEXT("pid"), static_cast<double>(Pid));
	Info->SetStringField(TEXT("host"), BindAddress);
	Info->SetNumberField(TEXT("port"), ListenPort);
	Info->SetStringField(TEXT("token"), AuthToken);
	Info->SetStringField(TEXT("project"), FApp::GetProjectName());
	Info->SetStringField(TEXT("project_dir"), FPaths::ConvertRelativePathToFull(FPaths::ProjectDir()));
	Info->SetStringField(TEXT("build_target"),
#if WITH_EDITOR
		IsRunningGame() ? TEXT("EditorGame") : (IsRunningDedicatedServer() ? TEXT("EditorServer") : TEXT("Editor"))
#elif UE_SERVER
		TEXT("DedicatedServer")
#else
		TEXT("Game")
#endif
	);
	Info->SetStringField(TEXT("platform"), FPlatformProperties::IniPlatformName());
	Info->SetStringField(TEXT("started_utc"), FDateTime::UtcNow().ToIso8601());

	FString JsonStr;
	TSharedRef<TJsonWriter<>> Writer = TJsonWriterFactory<>::Create(&JsonStr);
	FJsonSerializer::Serialize(Info, Writer);

	FFileHelper::SaveStringToFile(JsonStr, *SessionFilePath, FFileHelper::EEncodingOptions::ForceUTF8WithoutBOM);
}

void FUnrealPythonDebugModule::RemoveSessionDiscoveryFile()
{
	if (!SessionFilePath.IsEmpty() && FPaths::FileExists(SessionFilePath))
	{
		IFileManager::Get().Delete(*SessionFilePath, false, true, true);
	}
	SessionFilePath.Empty();
}

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

IMPLEMENT_MODULE(FUnrealPythonDebugModule, UnrealPythonDebug)
