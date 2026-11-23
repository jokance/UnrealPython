#include "Core/UPyHotReload.h"

#if WITH_EDITOR
// Engine headers go before the plugin headers that include Python.h, whose macros break later engine headers.
#include "DirectoryWatcherModule.h"
#include "IDirectoryWatcher.h"
#include "Framework/Application/SlateApplication.h"
#include "Framework/Notifications/NotificationManager.h"
#include "HAL/IConsoleManager.h"
#include "HAL/PlatformTime.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"
#include "Widgets/Notifications/SNotificationList.h"
#include "UPySettings.h"
#include "UPyCommon.h"
#include "Core/UPyConversion.h"
#include "Core/UPyGIL.h"
#include "Core/UPyPtr.h"
#include "Utils/UPyUtil.h"

#define LOCTEXT_NAMESPACE "UnrealPythonHotReload"

namespace UPyHotReload
{
	/** Python module that performs the reload. */
	const char* ReloaderModuleName = "ue_hotreload";

	/** Editors and source control write files in bursts; wait this long after the last change before reloading. */
	constexpr double SettleSeconds = 0.3;

	const FName DirectoryWatcherModuleName = TEXT("DirectoryWatcher");

	IDirectoryWatcher* GetDirectoryWatcher()
	{
		FDirectoryWatcherModule* DirectoryWatcherModule = FModuleManager::GetModulePtr<FDirectoryWatcherModule>(DirectoryWatcherModuleName);
		return DirectoryWatcherModule ? DirectoryWatcherModule->Get() : nullptr;
	}

	/** The modules of a reload by what happened to them (see ReloadReport in ue_hotreload) */
	struct FReloadResult
	{
		TArray<FString> Reloaded;
		TArray<FString> Rejected;
		TArray<FString> Failed;

		bool IsEmpty() const
		{
			return Reloaded.IsEmpty() && Rejected.IsEmpty() && Failed.IsEmpty();
		}
	};

	/** Read the module names in a field of a reload report: the items of a list, or the keys of a dictionary */
	void ReadModuleNames(PyObject* InReport, const char* InFieldName, TArray<FString>& OutModuleNames)
	{
		const FUPyObjectPtr Field = FUPyObjectPtr::StealReference(PyObject_GetAttrString(InReport, InFieldName));
		const FUPyObjectPtr Iterator = Field ? FUPyObjectPtr::StealReference(PyObject_GetIter(Field)) : FUPyObjectPtr();
		if (!Iterator)
		{
			UPyUtil::LogPythonError();
			return;
		}

		for (FUPyObjectPtr ModuleName = FUPyObjectPtr::StealReference(PyIter_Next(Iterator)); ModuleName; ModuleName = FUPyObjectPtr::StealReference(PyIter_Next(Iterator)))
		{
			OutModuleNames.Add(UPyUtil::PyObjectToUEString(ModuleName));
		}
		if (PyErr_Occurred())
		{
			UPyUtil::LogPythonError();
		}
	}

	/** Call a function of the reloader, with a list of strings unless InArgs is null, and return what the reload did (nothing for a function that does not reload) */
	FReloadResult CallReloader(const char* InFunctionName, const TArray<FString>* InArgs)
	{
		FReloadResult Result;
		if (!Py_IsInitialized())
		{
			return Result;
		}

		FUPyScopedGIL GIL;
		FUPyObjectPtr PyArgs;
		if (InArgs)
		{
			PyObject* PyArgList = nullptr;
			if (!UPyConversion::Pythonize(*InArgs, PyArgList))
			{
				UPyUtil::LogPythonError();
				return Result;
			}
			PyArgs = FUPyObjectPtr::StealReference(PyArgList);
		}

		const FUPyObjectPtr Reloader = FUPyObjectPtr::StealReference(PyImport_ImportModule(ReloaderModuleName));
		FUPyObjectPtr Report;
		if (Reloader)
		{
			Report = FUPyObjectPtr::StealReference(PyArgs ? PyObject_CallMethod(Reloader, InFunctionName, "O", PyArgs.GetPtr()) : PyObject_CallMethod(Reloader, InFunctionName, nullptr));
		}
		if (!Report)
		{
			UPyUtil::LogPythonError();
			return Result;
		}

		if (Report.GetPtr() != Py_None)
		{
			ReadModuleNames(Report, "reloaded", Result.Reloaded);
			ReadModuleNames(Report, "rejected", Result.Rejected);
			ReadModuleNames(Report, "failed", Result.Failed);
		}
		return Result;
	}

	/** Tell the user about the modules that kept their previous version; the reloader logs the details */
	void NotifyResult(const FReloadResult& InResult)
	{
		if (!FSlateApplication::IsInitialized())
		{
			return;
		}

		if (!InResult.Rejected.IsEmpty())
		{
			FNotificationInfo Info(FText::Format(LOCTEXT("RestartRequired", "Restart to apply the Python changes to {0}"), FText::FromString(FString::Join(InResult.Rejected, TEXT(", ")))));
			Info.SubText = LOCTEXT("RestartRequiredDetail", "These changes cannot keep the identity of existing definitions, so the previous version keeps running. See the Output Log for details.");
			Info.ExpireDuration = 10.0f;
			Info.bFireAndForget = true;
			FSlateNotificationManager::Get().AddNotification(Info);
		}

		if (!InResult.Failed.IsEmpty())
		{
			FNotificationInfo Info(FText::Format(LOCTEXT("ReloadFailed", "Python reload failed: {0}"), FText::FromString(FString::Join(InResult.Failed, TEXT(", ")))));
			Info.SubText = LOCTEXT("ReloadFailedDetail", "The previous version keeps running. See the Output Log for the error, then fix the script and save it again.");
			Info.ExpireDuration = 10.0f;
			Info.bFireAndForget = true;
			const TSharedPtr<SNotificationItem> Notification = FSlateNotificationManager::Get().AddNotification(Info);
			if (Notification.IsValid())
			{
				Notification->SetCompletionState(SNotificationItem::CS_Fail);
			}
		}
	}
}

FUPyHotReload& FUPyHotReload::Get()
{
	static FUPyHotReload Instance;
	return Instance;
}

void FUPyHotReload::Startup(const TArray<FString>& ScriptDirectories)
{
	if (ReloadCommand)
	{
		return;
	}

	ReloadCommand = IConsoleManager::Get().RegisterConsoleCommand(
		TEXT("UnrealPython.Reload"),
		TEXT("Reload the Python scripts whose files changed since they were loaded. Pass module names to reload those loaded modules instead, whether or not they changed, for example: UnrealPython.Reload game.player"),
		FConsoleCommandWithArgsDelegate::CreateRaw(this, &FUPyHotReload::OnReloadCommand),
		ECVF_Default);

	// A reload compares a script with the source that its loaded version was executed from: data takes the values that the file
	// changed, and a file that did not change is not executed again. The reloader tracks that source from here on.
	UPyHotReload::CallReloader("track_sources", &ScriptDirectories);

	// Scripts do not change under a commandlet that cooks or builds; reloading on demand stays available
	if (IsRunningCommandlet())
	{
		return;
	}

	FModuleManager::Get().LoadModule(UPyHotReload::DirectoryWatcherModuleName);
	IDirectoryWatcher* DirectoryWatcher = UPyHotReload::GetDirectoryWatcher();
	if (!DirectoryWatcher)
	{
		UE_LOG(LogUnrealPython, Warning, TEXT("Python scripts cannot be watched for hot reload on this platform; use the UnrealPython.Reload console command."));
		return;
	}

	for (const FString& ScriptDirectory : ScriptDirectories)
	{
		FDelegateHandle Handle;
		const IDirectoryWatcher::FDirectoryChanged Callback = IDirectoryWatcher::FDirectoryChanged::CreateRaw(this, &FUPyHotReload::OnDirectoryChanged);
		if (DirectoryWatcher->RegisterDirectoryChangedCallback_Handle(ScriptDirectory, Callback, Handle))
		{
			WatchedDirectories.Emplace(ScriptDirectory, Handle);
			UE_LOG(LogUnrealPython, Log, TEXT("Watching Python scripts for hot reload: %s"), *ScriptDirectory);
		}
		else
		{
			UE_LOG(LogUnrealPython, Warning, TEXT("Failed to watch Python scripts for hot reload: %s"), *ScriptDirectory);
		}
	}
}

void FUPyHotReload::Shutdown()
{
	if (ReloadCommand)
	{
		IConsoleManager::Get().UnregisterConsoleObject(ReloadCommand);
		ReloadCommand = nullptr;
	}

	if (IDirectoryWatcher* DirectoryWatcher = UPyHotReload::GetDirectoryWatcher())
	{
		for (const TPair<FString, FDelegateHandle>& WatchedDirectory : WatchedDirectories)
		{
			DirectoryWatcher->UnregisterDirectoryChangedCallback_Handle(WatchedDirectory.Key, WatchedDirectory.Value);
		}
	}

	WatchedDirectories.Reset();
	ModifiedScripts.Reset();
	bRescanRequired = false;
}

void FUPyHotReload::Tick(float DeltaTime)
{
	if (WatchedDirectories.IsEmpty())
	{
		return;
	}

	// The editor engine ticks the directory watcher; -game processes running editor binaries do not.
	if (!GIsEditor)
	{
		if (IDirectoryWatcher* DirectoryWatcher = UPyHotReload::GetDirectoryWatcher())
		{
			DirectoryWatcher->Tick(DeltaTime);
		}
	}

	if ((ModifiedScripts.IsEmpty() && !bRescanRequired) || !GetDefault<UUPySettings>()->bAutoReloadScripts)
	{
		return;
	}

	if (FPlatformTime::Seconds() - LastChangeTime < UPyHotReload::SettleSeconds)
	{
		return;
	}

	if (bRescanRequired)
	{
		ReloadAllModifiedScripts();
	}
	else
	{
		ReloadModifiedScripts();
	}
}

void FUPyHotReload::ReloadModifiedScripts()
{
	if (ModifiedScripts.IsEmpty())
	{
		return;
	}

	TArray<FString> ScriptFiles = ModifiedScripts.Array();
	ModifiedScripts.Reset();
	ScriptFiles.Sort();

	// A file that was saved without a change is not executed again
	UPyHotReload::NotifyResult(UPyHotReload::CallReloader("reload_modified", &ScriptFiles));
}

void FUPyHotReload::ReloadAllModifiedScripts()
{
	ModifiedScripts.Reset();
	bRescanRequired = false;

	const UPyHotReload::FReloadResult Result = UPyHotReload::CallReloader("reload_modified", nullptr);
	UPyHotReload::NotifyResult(Result);
	if (Result.IsEmpty())
	{
		UE_LOG(LogUnrealPython, Display, TEXT("No modified Python scripts to reload."));
	}
}

void FUPyHotReload::ReloadModules(const TArray<FString>& ModuleNames)
{
	UPyHotReload::NotifyResult(UPyHotReload::CallReloader("reload_modules", &ModuleNames));
}

void FUPyHotReload::OnDirectoryChanged(const TArray<FFileChangeData>& FileChanges)
{
	for (const FFileChangeData& FileChange : FileChanges)
	{
		if (FileChange.Action == FFileChangeData::FCA_RescanRequired)
		{
			// Switching branches, for example: every tracked script is compared with its file instead
			UE_LOG(LogUnrealPython, Log, TEXT("Too many file changes to track under %s; comparing every loaded Python script with its file."), *FileChange.Filename);
			bRescanRequired = true;
			LastChangeTime = FPlatformTime::Seconds();
			continue;
		}

		if (FileChange.Action != FFileChangeData::FCA_Added && FileChange.Action != FFileChangeData::FCA_Modified)
		{
			continue;
		}

		if (!FPaths::GetExtension(FileChange.Filename).Equals(TEXT("py"), ESearchCase::IgnoreCase))
		{
			continue;
		}

		ModifiedScripts.Add(FPaths::ConvertRelativePathToFull(FileChange.Filename));
		LastChangeTime = FPlatformTime::Seconds();
	}
}

void FUPyHotReload::OnReloadCommand(const TArray<FString>& Args)
{
	if (!Args.IsEmpty())
	{
		ReloadModules(Args);
		return;
	}

	// Also finds the changes that the watcher did not report
	ReloadAllModifiedScripts();
}

#undef LOCTEXT_NAMESPACE
#endif // WITH_EDITOR
