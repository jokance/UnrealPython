
#include "PyGameFramework/UPyGameInstance.h"
#include "Core/UPyGIL.h"
#include "Core/UPyConversion.h"
#include "Utils/UPyUtil.h"

UUPyGameInstance::UUPyGameInstance(const FObjectInitializer& ObjectInitializer)
	: Super(ObjectInitializer)
	, GameInstanceModuleName(TEXT("game_instance"))
	, GameInstanceFactoryFunctionName(TEXT("create_game_instance"))
{
}

void UUPyGameInstance::CallGameInstanceFunction(const char* FunctionName, PyObject* PyArgs)
{
	if (!Py_IsInitialized() || !GameInstanceObject)
	{
		return;
	}

	FUPyScopedGIL GIL;
	FUPyObjectPtr PyFunc = GetCallableAttribute(GameInstanceObject, FunctionName);
	if (!PyFunc)
	{
		return;
	}

	FUPyObjectPtr Result = FUPyObjectPtr::StealReference(PyObject_CallObject(PyFunc, PyArgs));
	if (!Result)
	{
		if (PyErr_Occurred())
		{
			UPyUtil::LogPythonError();
		}
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to call Python GameInstance function '%s.%s'."), *GameInstanceModuleName, UTF8_TO_TCHAR(FunctionName));
	}
}

bool UUPyGameInstance::EnsureModuleLoaded()
{
	if (GameInstanceModuleName.IsEmpty())
	{
		return false;
	}

	if (GameInstanceModule)
	{
		return true;
	}

	GameInstanceModule = FUPyObjectPtr::StealReference(PyImport_ImportModule(TCHAR_TO_UTF8(*GameInstanceModuleName)));
	if (!GameInstanceModule)
	{
		if (PyErr_Occurred())
		{
			UPyUtil::LogPythonError();
		}
		UE_LOG(LogUnrealPython, Warning, TEXT("Failed to import Python module '%s'. Game instance callbacks will not be executed."), *GameInstanceModuleName);
		return false;
	}

	return true;
}

bool UUPyGameInstance::CreateGameInstanceObject()
{
	if (GameInstanceObject)
	{
		return true;
	}

	if (!EnsureModuleLoaded())
	{
		return false;
	}

	if (GameInstanceFactoryFunctionName.IsEmpty())
	{
		UE_LOG(LogUnrealPython, Error, TEXT("GameInstanceFactoryFunctionName is empty for Python module '%s'."), *GameInstanceModuleName);
		return false;
	}

	FUPyObjectPtr PyFactory = GetCallableAttribute(GameInstanceModule, TCHAR_TO_UTF8(*GameInstanceFactoryFunctionName));
	if (!PyFactory)
	{
		return false;
	}

	FUPyObjectPtr PySelf = FUPyObjectPtr::StealReference(UPyConversion::PythonizeObject(this));
	if (!PySelf)
	{
		UPyUtil::LogPythonError();
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to pythonize game instance for '%s.%s'."), *GameInstanceModuleName, *GameInstanceFactoryFunctionName);
		return false;
	}

	GameInstanceObject = FUPyObjectPtr::StealReference(PyObject_CallOneArg(PyFactory, PySelf));
	if (!GameInstanceObject)
	{
		if (PyErr_Occurred())
		{
			UPyUtil::LogPythonError();
		}
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to call Python function '%s.%s'."), *GameInstanceModuleName, *GameInstanceFactoryFunctionName);
		return false;
	}

	if (GameInstanceObject == Py_None)
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Python function '%s.%s' returned None."), *GameInstanceModuleName, *GameInstanceFactoryFunctionName);
		GameInstanceObject.Reset();
		return false;
	}

	return true;
}

FUPyObjectPtr UUPyGameInstance::GetCallableAttribute(PyObject* Target, const char* FunctionName, bool bWarnIfNotCallable)
{
	FUPyObjectPtr PyFunc;
	const int Found = Target ? PyObject_GetOptionalAttrString(Target, FunctionName, &PyFunc.Get()) : 0;
	if (Found < 0)
	{
		UPyUtil::LogPythonError();
		return FUPyObjectPtr();
	}
	if (!Found)
	{
		UE_LOG(LogUnrealPython, Verbose, TEXT("Python function '%s.%s' not found, skipping."), *GameInstanceModuleName, UTF8_TO_TCHAR(FunctionName));
		return FUPyObjectPtr();
	}

	if (PyCallable_Check(PyFunc))
	{
		return PyFunc;
	}

	if (bWarnIfNotCallable)
	{
		UE_LOG(LogUnrealPython, Warning, TEXT("Python attribute '%s.%s' is not callable."), *GameInstanceModuleName, UTF8_TO_TCHAR(FunctionName));
	}
	return FUPyObjectPtr();
}

void UUPyGameInstance::CleanupModule()
{
	if (Py_IsInitialized())
	{
		FUPyScopedGIL GIL;
		GameInstanceObject.Reset();
		GameInstanceModule.Reset();
	}
	else
	{
		GameInstanceObject.Release();
		GameInstanceModule.Release();
	}
}

void UUPyGameInstance::Init()
{
	Super::Init();
	
	if (!Py_IsInitialized())
	{
		return;
	}

	FUPyScopedGIL GIL;

	if (CreateGameInstanceObject())
	{
		FUPyObjectPtr PySelf = FUPyObjectPtr::StealReference(UPyConversion::PythonizeObject(this));
		FUPyObjectPtr PyArgs = FUPyObjectPtr::StealReference(PySelf ? PyTuple_Pack(1, PySelf.Get()) : nullptr);
		if (!PyArgs)
		{
			UPyUtil::LogPythonError();
			UE_LOG(LogUnrealPython, Error, TEXT("Failed to pythonize game instance for init callback."));
			return;
		}

		CallGameInstanceFunction("init", PyArgs);

		if (GetCallableAttribute(GameInstanceObject, "tick", false))
		{
			RegisterTicker();
		}
	}
}

void UUPyGameInstance::Shutdown()
{
	UnregisterTicker();

	CallGameInstanceFunction("shutdown");
	CleanupModule();
	
	Super::Shutdown();
}

void UUPyGameInstance::OnStart()
{
	Super::OnStart();

	CallGameInstanceFunction("on_start");
}

bool UUPyGameInstance::Tick(float DeltaTime)
{
	if (IsEngineExitRequested() || !Py_IsInitialized())
	{
		return false;
	}
	
	FUPyScopedGIL GIL;
	
	FUPyObjectPtr TickFunc = GetCallableAttribute(GameInstanceObject, "tick");
	if (!TickFunc)
	{
		return true;
	}

	FUPyObjectPtr PyDeltaTime = FUPyObjectPtr::StealReference(PyFloat_FromDouble(DeltaTime));
	FUPyObjectPtr Result = FUPyObjectPtr::StealReference(PyDeltaTime ? PyObject_CallOneArg(TickFunc, PyDeltaTime) : nullptr);
	if (!Result)
	{
		UPyUtil::LogPythonError();
	}

	return true;
}

void UUPyGameInstance::RegisterTicker()
{
	if (TickerHandle.IsValid())
	{
		return;
	}
	
	TickerHandle = FTSTicker::GetCoreTicker().AddTicker(
		FTickerDelegate::CreateUObject(this, &UUPyGameInstance::Tick),
		0.0f  // Tick every frame
	);
}

void UUPyGameInstance::UnregisterTicker()
{
	if (TickerHandle.IsValid())
	{
		FTSTicker::GetCoreTicker().RemoveTicker(TickerHandle);
		TickerHandle.Reset();
	}
}
