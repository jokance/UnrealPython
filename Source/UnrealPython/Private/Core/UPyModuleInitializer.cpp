
#include "UPyModuleInitializer.h"
#include <cstring>
#include "Core/UPyPtr.h"
#include "Core/UPyCore.h"
#include "Engine/BlueprintGeneratedClass.h"
#include "Engine/UserDefinedEnum.h"
#include "StructUtils/UserDefinedStruct.h"
#include "Utils/UPyGenUtil.h"
#include "DynamicTypes/UPyConstant.h"
#include "DynamicTypes/UPyMethodWithClosure.h"
#include "Wrapper/UPyWrapperEnum.h"
#include "Wrapper/UPyWrapperObjectBase.h"
#include "Wrapper/UPyWrapperObject.h"
#include "Wrapper/UPyWrapperTypeRegistry.h"
#include "Wrapper/UPyWrapperStruct.h"
#include "Wrapper/UPyWrapperArray.h"
#include "Wrapper/UPyWrapperSet.h"
#include "Wrapper/UPyWrapperFieldPath.h"
#include "Wrapper/UPyWrapperFixedArray.h"
#include "Wrapper/UPyWrapperDelegate.h"
#include "Wrapper/UPyWrapperMap.h"
#include "Wrapper/AutoGen/UPyAutoGenWrapper.h"
#include "Subclassing/UPyGeneratedClass.h"
#include "Subclassing/UPyGeneratedStruct.h"
#include "Subclassing/UPyGeneratedEnum.h"

extern PyMethodDef UEPyMethodDefs[];

// ue模块类型
static PyTypeObject UPyUEModuleType = {
	PyVarObject_HEAD_INIT(nullptr, 0)
	"UPyUEModule",
};

static PyObject* Getattro2UEModule(PyObject* Self, PyObject* AttrName)
{
	PyObject* FoundPyType = UPyUEModuleType.tp_base->tp_getattro(Self, AttrName);
	if (FoundPyType || !PyErr_ExceptionMatches(PyExc_AttributeError))
	{
		return FoundPyType;
	}

	PyErr_Clear();

	Py_ssize_t Length = 0;
	const char* AttrStr = PyUnicode_AsUTF8AndSize(AttrName, &Length);
	if (!AttrStr || PyErr_Occurred())
	{
		return nullptr;
	}

	// Unreal type names cannot contain embedded NULs. Never resolve a truncated prefix.
	if (!std::memchr(AttrStr, '\0', Length))
	{
		FoundPyType = FUPyModuleInitializer::Get().FindOrAddPyTypeByName(UTF8_TO_TCHAR(AttrStr));
	}
	if (!FoundPyType && !PyErr_Occurred())
	{
		PyErr_Format(PyExc_AttributeError, "module 'ue' has no attribute '%U'", AttrName);
	}

	return FoundPyType;
}

FUPyModuleInitializer& FUPyModuleInitializer::Get()
{
	static FUPyModuleInitializer PyModuleInitializer;
	return PyModuleInitializer;
}

bool FUPyModuleInitializer::InitializeModules()
{
	if (bIsInitialized)
	{
		return true;
	}

	InitializeUPyConstant();
	InitializeUPyMethodWithClosure();

	if (!InitializeMainModule())
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to initialize main module"));
		CleanupModules();
		return false;
	}

	if (!InitializeUEModule())
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to initialize ue module"));
		CleanupModules();
		return false;
	}

	ConfigureModuleGlobals();

	InitializeCoreModule();

	bIsInitialized = true;
	return true;
}

void FUPyModuleInitializer::CleanupModules()
{
	PyUEDict.Reset();
	PyUEModule.Reset();
	PyMainDict.Reset();
	PyMainModule.Reset();
	ShutdownUPyMethodWithClosure();

	bIsInitialized = false;
}

PyObject* FUPyModuleInitializer::FindOrAddPyTypeByName(const FString& AttrName)
{
	if (!PyUEDict)
	{
		return nullptr;
	}

	UClass* Class = nullptr;
	UScriptStruct* Struct = nullptr;
	UEnum* Enum = nullptr;

	TArray<UObject*> Objects;
	StaticFindAllObjects(Objects, nullptr, *AttrName);

	for (UObject* Object : Objects)
	{
		if (Object->IsA(UClass::StaticClass()))
		{
			Class = (UClass*)Object;
			break;
		}

		if (!Struct && Object->IsA(UScriptStruct::StaticClass()))
		{
			Struct = (UScriptStruct*)Object;
		}

		if (!Enum && Object->IsA(UEnum::StaticClass()))
		{
			Enum = (UEnum*)Object;
		}
	}

	const PyTypeObject* PyType = nullptr;
	FUPyWrapperTypeRegistry& Registry = FUPyWrapperTypeRegistry::Get();
	if (Class)
	{
		if (Class->HasAnyInternalFlags(EInternalObjectFlags::Native))
		{
			check(!((UObject*)Class)->IsA<UBlueprintGeneratedClass>());
			PyType = Registry.GetWrappedClassType(Class);
		}
	}
	else if (Struct)
	{
		if (Struct->HasAnyInternalFlags(EInternalObjectFlags::Native))
		{
			check(!Struct->IsA<UUserDefinedStruct>());
			PyType = Registry.GetWrappedStructType(Struct);
		}
	}
	else if (Enum && Enum->HasAnyInternalFlags(EInternalObjectFlags::Native))
	{
		check(!Enum->IsA<UUserDefinedEnum>());
		PyType = Registry.GetWrappedEnumType(Enum);
	}

	if (!PyType || PyDict_SetItemString(PyUEDict, PyType->tp_name, (PyObject*)PyType) < 0)
	{
		return nullptr;
	}
	return Py_NewRef((PyObject*)PyType);
}

bool FUPyModuleInitializer::InitializeMainModule()
{
	PyMainModule = FUPyObjectPtr::StealReference(PyImport_ImportModule("__main__"));
	if (PyMainModule)
	{
		PyMainDict = FUPyObjectPtr::NewReference(PyModule_GetDict(PyMainModule));
		if (PyMainDict)
		{
			return true;
		}
	}
	return false;
}

bool FUPyModuleInitializer::InitializeUEModule()
{
	const char* UEModuleName = "ue";

	PyTypeObject* UEModuleType = &UPyUEModuleType;
	UEModuleType->tp_base = &PyModule_Type;
	UEModuleType->tp_flags = Py_TPFLAGS_DEFAULT;
	UEModuleType->tp_getattro = Getattro2UEModule;
	if (PyType_Ready(&UPyUEModuleType) < 0)
	{
		return false;
	}

	PyUEModule = FUPyObjectPtr::NewReference(PyImport_AddModule(UEModuleName));
	if (!PyUEModule)
	{
		return false;
	}

	if (PyModule_AddFunctions(PyUEModule, UEPyMethodDefs) < 0)
	{
		return false;
	}

	Py_SET_TYPE(PyUEModule, UEModuleType);

	PyUEDict = FUPyObjectPtr::NewReference(PyModule_GetDict(PyUEModule));

	return PyUEDict.IsValid();
}

void FUPyModuleInitializer::InitializeCoreModule()
{
	UPyUtil::GetPythonTypeContainerSingleton().Reset(::NewObject<UPackage>(nullptr, TEXT("/Engine/UPyTypes"), RF_Public | RF_Transient));
	UPyUtil::GetPythonTypeContainerSingleton()->SetPackageFlags(PKG_ContainsScript);

	UPyGenUtil::FNativePythonModule NativePythonModule;
	NativePythonModule.PyModuleMethods = UEPyMethodDefs;

	NativePythonModule.PyModule = PyUEModule;

	InitializeUPyDelegateHandle(NativePythonModule);
	InitializeUPyScopedSlowTask(NativePythonModule);
	InitializeUPyObjectIterator(NativePythonModule);
	InitializeUPyClassIterator(NativePythonModule);
	InitializeUPyStructIterator(NativePythonModule);
	InitializeUPyTypeIterator(NativePythonModule);
	InitializeUPyUValueDef(NativePythonModule);
	InitializeUPyFPropertyDef(NativePythonModule);
	InitializeUPyUFunctionDef(NativePythonModule);

	InitializeUPyUFunctionDecorator(NativePythonModule);
	InitializeUPyUClassDecorator(NativePythonModule);
	InitializeUPyUEnumDecorator(NativePythonModule);
	InitializeUPyUStructDecorator(NativePythonModule);

	InitializeUPyWrapperBase(NativePythonModule);
	InitializeUPyWrapperObjectBase(NativePythonModule);
	InitializeUPyWrapperObject(NativePythonModule);
	InitializeUPyWrapperStruct(NativePythonModule);
	InitializeUPyWrapperEnum(NativePythonModule);
	InitializeUPyWrapperArray(NativePythonModule);
	InitializeUPyWrapperSet(NativePythonModule);
	InitializeUPyWrapperMap(NativePythonModule);
	InitializeUPyWrapperFixedArray(NativePythonModule);
	InitializeUPyWrapperFieldPath(NativePythonModule);
	InitializeUPyWrapperDelegate(NativePythonModule);

	InitializeAutoGenWrapperTypes(NativePythonModule);

	FUnrealPythonModule::OnInitializePythonWrappers.Broadcast();

	FUPyWrapperTypeRegistry::Get().StartCreateAutoWrappedTypes(NativePythonModule);
	FUPyWrapperTypeRegistry::Get().RegisterNativePythonModule(MoveTemp(NativePythonModule));
}

void FUPyModuleInitializer::ConfigureModuleGlobals()
{
#if UE_BUILD_SHIPPING
	PyDict_SetItemString(PyUEDict, "BUILD_SHIPPING", Py_True);
#else
	PyDict_SetItemString(PyUEDict, "BUILD_SHIPPING", Py_False);
#endif

	PyDict_SetItemString(PyUEDict, "GIsEditor", FUPyObjectPtr::StealReference(PyBool_FromLong(GIsEditor)));
}
