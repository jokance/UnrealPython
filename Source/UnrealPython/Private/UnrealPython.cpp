
#include "UnrealPython.h"
#include "UPyCommon.h"
#include "UPyManager.h"
#include "Core/UPyModuleInitializer.h"
#include "Core/UPyVirtualMachine.h"
#if WITH_EDITOR
#include "ToolMenus.h"
#include "Core/UPyGIL.h"
#include "Core/UPyCommandExecutor.h"
#include "Features/IModularFeatures.h"
#include "Misc/CoreDelegates.h"
#endif

#define LOCTEXT_NAMESPACE "FUnrealPythonModule"

FOnInitializePythonWrappers FUnrealPythonModule::OnInitializePythonWrappers;

void FUnrealPythonModule::StartupModule()
{
	if (IsRunningCommandlet())
	{
		UE_LOG(LogUnrealPython, Log, TEXT("Skipping Python VM initialization while running a commandlet."));
		return;
	}

	UUPyManager* PyManager = UUPyManager::Get();
	PyManager->Initialize();

#if WITH_EDITOR
	if (FUPyVirtualMachine::Get().IsInitialized())
	{
		CmdExec = new FUnrealPythonCommandExecutor();
		IModularFeatures::Get().RegisterModularFeature(IConsoleCommandExecutor::ModularFeatureName(), CmdExec);
		// OutputLog observes this feature and must still be loaded when it is removed.
		FCoreDelegates::OnPreExit.AddRaw(this, &FUnrealPythonModule::UnregisterCommandExecutor);

		MenuStartupHandle = UToolMenus::RegisterStartupCallback(FSimpleMulticastDelegate::FDelegate::CreateLambda([]()
		{
			UToolMenus::Get()->RegisterStringCommandHandler("UnrealPython", FToolMenuExecuteString::CreateLambda([](const FString& InString, const FToolMenuContext& InContext)
			{
				if (!Py_IsInitialized())
				{
					UE_LOG(LogUnrealPython, Error, TEXT("Cannot execute Python because the interpreter is not initialized."));
					return;
				}

				FUPyScopedGIL GIL;
				PyRun_SimpleString(TCHAR_TO_UTF8(*InString));
			}));
		}));
	}
#endif
}

#if WITH_EDITOR
void FUnrealPythonModule::UnregisterCommandExecutor()
{
	if (CmdExec)
	{
		IModularFeatures::Get().UnregisterModularFeature(IConsoleCommandExecutor::ModularFeatureName(), CmdExec);
		delete CmdExec;
		CmdExec = nullptr;
	}
}
#endif

void FUnrealPythonModule::ShutdownModule()
{
	if (IsRunningCommandlet())
	{
		return;
	}

#if WITH_EDITOR
	FCoreDelegates::OnPreExit.RemoveAll(this);
	UnregisterCommandExecutor();

	UToolMenus::UnRegisterStartupCallback(MenuStartupHandle);
	UToolMenus::UnregisterOwner(this);
	if (UToolMenus* ToolMenus = UToolMenus::TryGet())
	{
		ToolMenus->UnregisterStringCommandHandler("UnrealPython");
	}
#endif

	if (FUPyVirtualMachine::Get().IsInitialized())
	{
		UUPyManager::Get()->Shutdown();
	}
}

FUnrealPythonModule& FUnrealPythonModule::Get()
{
	return FModuleManager::LoadModuleChecked<FUnrealPythonModule>("UnrealPython");
}

FOnInitializePythonWrappers& FUnrealPythonModule::GetOnInitializePythonWrappers()
{
	return OnInitializePythonWrappers;
}

void* FUnrealPythonModule::GetPyUEModule()
{
	return FUPyModuleInitializer::Get().GetPyUEModule();
}

#undef LOCTEXT_NAMESPACE
	
IMPLEMENT_MODULE(FUnrealPythonModule, UnrealPython)
