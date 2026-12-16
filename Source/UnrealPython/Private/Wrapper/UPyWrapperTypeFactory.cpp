
#include "Wrapper/UPyWrapperTypeFactory.h"
#include "Wrapper/UPyReferenceCollector.h"
#include "Core/UPyGIL.h"
#include "Wrapper/UPyWrapperObjectBase.h"
#include "Wrapper/UPyWrapperTypeRegistry.h"
#include "Wrapper/UPyWrapperStruct.h"
#include "Wrapper/UPyWrapperFieldPath.h"
#include "Wrapper/UPyWrapperOwnerContext.h"
#include "Wrapper/UPyWrapperArray.h"
#include "Wrapper/UPyWrapperFixedArray.h"
#include "Wrapper/UPyWrapperSet.h"
#include "Wrapper/UPyWrapperMap.h"
#include "Wrapper/UPyWrapperDelegate.h"
#include "Subclassing/UPyGeneratedClass.h"
#include "UObject/UObjectGlobals.h"

namespace
{

void InvalidateOwnedDelegate(FUPyWrapperDelegate* InSelf)
{
	FUPyReferenceCollector::Get().RemoveWrappedInstance(InSelf);
	InSelf->CallableProxies.Reset();
	if (FScriptDelegate* CacheKey = (InSelf->DelegateInstance && InSelf->DelegateInstance != &InSelf->InternalDelegateInstance) ? InSelf->DelegateInstance : reinterpret_cast<FScriptDelegate*>(InSelf->PropAddr))
	{
		FUPyWrapperDelegateFactory::Get().UnmapInstance(CacheKey);
	}
	if (InSelf->OwnerContext.HasOwner())
	{
		InSelf->OwnerContext.Reset();
	}
	InSelf->DelegateInstance = nullptr;
	InSelf->PropAddr = nullptr;
	InSelf->DelegateProp = nullptr;
}

void InvalidateOwnedMulticastDelegate(FUPyWrapperMulticastDelegate* InSelf)
{
	FUPyReferenceCollector::Get().RemoveWrappedInstance(InSelf);
	InSelf->CallableProxies.Reset();
	if (FMulticastScriptDelegate* CacheKey = (InSelf->DelegateInstance && InSelf->DelegateInstance != &InSelf->InternalDelegateInstance) ? InSelf->DelegateInstance : reinterpret_cast<FMulticastScriptDelegate*>(InSelf->PropAddr))
	{
		FUPyWrapperMulticastDelegateFactory::Get().UnmapInstance(CacheKey);
	}
	if (InSelf->OwnerContext.HasOwner())
	{
		InSelf->OwnerContext.Reset();
	}
	InSelf->DelegateInstance = nullptr;
	InSelf->PropAddr = nullptr;
	InSelf->DelegateProp = nullptr;
}

void InvalidateOwnedPyProp(FUPyWrapperBase* PyProp)
{
	if (!PyProp)
	{
		return;
	}

	PyObject* PyObj = reinterpret_cast<PyObject*>(PyProp);
	if (PyObject_TypeCheck(PyObj, &UPyWrapperArrayType))
	{
		FUPyWrapperArray::Deinit(reinterpret_cast<FUPyWrapperArray*>(PyProp));
	}
	else if (PyObject_TypeCheck(PyObj, &UPyWrapperFixedArrayType))
	{
		FUPyWrapperFixedArray::Deinit(reinterpret_cast<FUPyWrapperFixedArray*>(PyProp));
	}
	else if (PyObject_TypeCheck(PyObj, &UPyWrapperSetType))
	{
		FUPyWrapperSet::Deinit(reinterpret_cast<FUPyWrapperSet*>(PyProp));
	}
	else if (PyObject_TypeCheck(PyObj, &UPyWrapperMapType))
	{
		FUPyWrapperMap::Deinit(reinterpret_cast<FUPyWrapperMap*>(PyProp));
	}
	else if (PyObject_TypeCheck(PyObj, &UPyWrapperStructType))
	{
		FUPyWrapperStruct::Deinit(reinterpret_cast<FUPyWrapperStruct*>(PyProp));
	}
	else if (PyObject_TypeCheck(PyObj, &UPyWrapperDelegateType))
	{
		InvalidateOwnedDelegate(reinterpret_cast<FUPyWrapperDelegate*>(PyProp));
	}
	else if (PyObject_TypeCheck(PyObj, &UPyWrapperMulticastDelegateType))
	{
		InvalidateOwnedMulticastDelegate(reinterpret_cast<FUPyWrapperMulticastDelegate*>(PyProp));
	}
}

#if WITH_EDITOR
/** Whether a wrapper of this Python type was created for an instance of the given class. */
bool IsWrapperTypeOfClass(const PyTypeObject* WrapperType, const UClass* Class)
{
	if (WrapperType == FUPyWrapperTypeRegistry::Get().GetWrappedClassType(Class))
	{
		return true;
	}

	// A replaced Python generated class is no longer registered, but still knows its Python type.
	const UUPyGeneratedClass* GeneratedClass = Cast<UUPyGeneratedClass>(Class);
	return GeneratedClass && GeneratedClass->GetPythonType() == WrapperType;
}

/** Change the Python type of a wrapper, keeping the references held on heap types balanced. */
void SetWrapperType(PyObject* Wrapper, PyTypeObject* NewType)
{
	PyTypeObject* OldType = Py_TYPE(Wrapper);
	if (PyType_HasFeature(NewType, Py_TPFLAGS_HEAPTYPE))
	{
		Py_INCREF(NewType);
	}

	Py_SET_TYPE(Wrapper, NewType);

	if (PyType_HasFeature(OldType, Py_TPFLAGS_HEAPTYPE))
	{
		Py_DECREF(OldType);
	}
}
#endif

} // namespace

#if WITH_EDITOR
void FUPyWrapperObjectFactory::OnObjectsReplaced(const TMap<UObject*, UObject*>& ReplacementMap)
{
	for (auto& Pair : ReplacementMap)
	{
		UObject* OldObject = Pair.Key;
		UObject* NewObject = Pair.Value;

		if (NewObject == nullptr || NewObject == OldObject)
		{
			continue;
		}

		if (FUPyWrapperObjectBase* NewObjectWrapper = FindInstance(NewObject))
		{
			if (!MappedInstances.Contains(OldObject))
			{
				continue;
			}

			// Re-instancing created a wrapper while constructing the new object (to call its _post_init);
			// retire it so that the wrapper existing Python code holds follows the object instead.
			FUPyScopedGIL Gil;
			NewObjectWrapper->ObjectInstance = nullptr;
			UnmapInstance(NewObject);
		}

		if (FUPyWrapperObjectBase** WrapperPtr = MappedInstances.Find(OldObject))
		{
			FUPyWrapperObjectBase* Wrapper = *WrapperPtr;
			PyTypeObject* NewExpectedType = const_cast<PyTypeObject*>(FUPyWrapperTypeRegistry::Get().GetWrappedClassType(NewObject->GetClass()));
			PyTypeObject* CurrentType = Py_TYPE((PyObject*)Wrapper);
			if (NewExpectedType && CurrentType != NewExpectedType && IsWrapperTypeOfClass(CurrentType, OldObject->GetClass())
				&& CurrentType->tp_basicsize == NewExpectedType->tp_basicsize)
			{
				FUPyScopedGIL Gil;
				SetWrapperType((PyObject*)Wrapper, NewExpectedType);
			}

			Wrapper->ObjectInstance = NewObject;
			MappedInstances.Remove(OldObject);
			MappedInstances.Add(NewObject, Wrapper);
		}

		RemoveOwnedPyProps(OldObject);
	}
}
#endif

void FUPyWrapperObjectFactory::MapInstance(UObject* InUnrealInstance, FUPyWrapperObjectBase* InPythonInstance)
{
	Py_INCREF(InPythonInstance);

	TUPyWrapperTypeFactory::MapInstance(InUnrealInstance, InPythonInstance);
}

void FUPyWrapperObjectFactory::UnmapInstance(UObject* InUnrealInstance)
{
	FUPyWrapperObjectBase* PyObj = FindInstance(InUnrealInstance);
	if (PyObj)
	{
		TUPyWrapperTypeFactory::UnmapInstance(InUnrealInstance);
		Py_DECREF(PyObj);
	}
}

FUPyWrapperObjectFactory& FUPyWrapperObjectFactory::Get()
{
	static FUPyWrapperObjectFactory Instance;
	return Instance;
}

FUPyWrapperObjectBase* FUPyWrapperObjectFactory::CreateInstance(UObject* InUnrealInstance)
{
	if (!InUnrealInstance)
	{
		return nullptr;
	}

	const PyTypeObject* PyType = FUPyWrapperTypeRegistry::Get().GetWrappedClassType(InUnrealInstance->GetClass());
	return CreateInstanceInternal(InUnrealInstance, PyType, [InUnrealInstance](FUPyWrapperObjectBase* InSelf)
	{
		return FUPyWrapperObjectBase::Init(InSelf, InUnrealInstance);
	}, false);
}

FUPyWrapperObjectBase* FUPyWrapperObjectFactory::CreateInstance(const PyTypeObject* InPyType, UObject* InUnrealInstance)
{
	if (!InUnrealInstance || !InPyType)
	{
		return nullptr;
	}

	return CreateInstanceInternal(InUnrealInstance, InPyType, [InUnrealInstance](FUPyWrapperObjectBase* InSelf)
	{
		return FUPyWrapperObjectBase::Init(InSelf, InUnrealInstance);
	}, false);
}

FUPyWrapperObjectBase* FUPyWrapperObjectFactory::CreateInstance(UClass* InInterfaceClass, UObject* InUnrealInstance)
{
	if (!InInterfaceClass || !InUnrealInstance)
	{
		return nullptr;
	}

	const PyTypeObject* PyType = FUPyWrapperTypeRegistry::Get().GetWrappedClassType(InInterfaceClass);
	return CreateInstanceInternal(InUnrealInstance, PyType, [InUnrealInstance](FUPyWrapperObjectBase* InSelf)
	{
		return FUPyWrapperObjectBase::Init(InSelf, InUnrealInstance);
	}, false);
}

void FUPyWrapperObjectFactory::AddOwnedPyProp(UObject* InUnrealInstance, FUPyWrapperBase* PyProp)
{
	if (!ContainsInstance(InUnrealInstance))
	{
		return;
	}

	auto& PyProps = MappedOwnedPyProps.FindOrAdd(InUnrealInstance);
	if (PyProps.Contains(PyProp))
	{
		return;
	}

	Py_INCREF(PyProp);
	PyProps.Add(PyProp);
}

void FUPyWrapperObjectFactory::RemoveOwnedPyProp(UObject* InUnrealInstance, FUPyWrapperBase* PyProp)
{
	if (auto* PyProps = MappedOwnedPyProps.Find(InUnrealInstance))
	{
		if (PyProps->Remove(PyProp) > 0)
		{
			Py_DECREF(PyProp);
		}
		if (PyProps->Num() == 0)
		{
			MappedOwnedPyProps.Remove(InUnrealInstance);
		}
	}
}

void FUPyWrapperObjectFactory::RemoveOwnedPyProps(const UObject* InUnrealInstance)
{
	FUPyScopedGIL Gil;
	if (auto* PyPropsPtr = MappedOwnedPyProps.Find(InUnrealInstance))
	{
		TSet<FUPyWrapperBase*> PyProps = MoveTemp(*PyPropsPtr);
		MappedOwnedPyProps.Remove(InUnrealInstance);

		for (FUPyWrapperBase* PyProp : PyProps)
		{
			InvalidateOwnedPyProp(PyProp);
			Py_XDECREF(PyProp);
		}
	}
}

FUPyWrapperStructFactory& FUPyWrapperStructFactory::Get()
{
	static FUPyWrapperStructFactory Instance;
	return Instance;
}

FUPyWrapperStruct* FUPyWrapperStructFactory::CreateInstance(const UScriptStruct* InStruct, void* InUnrealInstance, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InStruct || !InUnrealInstance)
	{
		return nullptr;
	}

	const PyTypeObject* PyType = FUPyWrapperTypeRegistry::Get().GetWrappedStructType(InStruct);
	return CreateInstanceInternal(InUnrealInstance, PyType, [InStruct, InUnrealInstance, &InOwnerContext, InConversionMethod](FUPyWrapperStruct* InSelf)
	{
		return FUPyWrapperStruct::Init(InSelf, InOwnerContext, InStruct, InUnrealInstance, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
}

FUPyWrapperStruct* FUPyWrapperStructFactory::CreateInstance(const PyTypeObject* InPyType, const UScriptStruct* InStruct, void* InUnrealInstance, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InPyType || !InUnrealInstance || !InStruct)
	{
		return nullptr;
	}
	return CreateInstanceInternal(InUnrealInstance, InPyType, [InStruct, InUnrealInstance, &InOwnerContext, InConversionMethod](FUPyWrapperStruct* InSelf)
	{
		return FUPyWrapperStruct::Init(InSelf, InOwnerContext, InStruct, InUnrealInstance, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
}

void FUPyWrapperStructFactory::AddOwnedPyProp(FUPyWrapperStruct* InOwnerStruct, FUPyWrapperBase* PyProp)
{
	if (!InOwnerStruct || !PyProp)
	{
		return;
	}
	// Non-owning tracking: child OwnerContext already holds a strong reference to InOwnerStruct.
	MappedOwnedPyProps.FindOrAdd(InOwnerStruct).Add(PyProp);
}

void FUPyWrapperStructFactory::RemoveOwnedPyProp(FUPyWrapperStruct* InOwnerStruct, FUPyWrapperBase* PyProp)
{
	if (!InOwnerStruct || !PyProp)
	{
		return;
	}
	if (TSet<FUPyWrapperBase*>* PyProps = MappedOwnedPyProps.Find(InOwnerStruct))
	{
		PyProps->Remove(PyProp);
		if (PyProps->Num() == 0)
		{
			MappedOwnedPyProps.Remove(InOwnerStruct);
		}
	}
}

void FUPyWrapperStructFactory::RemoveOwnedPyProps(FUPyWrapperStruct* InOwnerStruct)
{
	if (!InOwnerStruct)
	{
		return;
	}
	if (TSet<FUPyWrapperBase*>* PyPropsPtr = MappedOwnedPyProps.Find(InOwnerStruct))
	{
		FUPyScopedGIL Gil;
		FUPyObjectPtr KeepAlive = Py_REFCNT(InOwnerStruct) > 0 ? FUPyObjectPtr::NewReference(reinterpret_cast<PyObject*>(InOwnerStruct)) : FUPyObjectPtr();
		TSet<FUPyWrapperBase*> PyProps = MoveTemp(*PyPropsPtr);
		MappedOwnedPyProps.Remove(InOwnerStruct);
		for (FUPyWrapperBase* PyProp : PyProps)
		{
			InvalidateOwnedPyProp(PyProp);
		}
	}
}

// template <typename PyStructType>
// PyStructType* FUPyWrapperStructFactory::CreateInstance(void* InUnrealInstance, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
// {
// 	if (!InUnrealInstance)
// 	{
// 		return nullptr;
// 	}
//
// 	const PyTypeObject* PyType = PyStructType::GetPyType();
//
// 	PyStructType* PyInstance = (PyStructType*)CreateInstanceInternal(InUnrealInstance, PyType, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
// 	if (PyInstance)
// 	{
// 		PyStructType::Init(PyInstance, InUnrealInstance);
// 	}
// 	return PyInstance;
// }

FUPyWrapperDelegateFactory& FUPyWrapperDelegateFactory::Get()
{
	static FUPyWrapperDelegateFactory Instance;
	return Instance;
}

FUPyWrapperDelegate* FUPyWrapperDelegateFactory::CreateInstance(const UFunction* InDelegateSignature, FScriptDelegate* InUnrealInstance, const FDelegateProperty* InProp, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InDelegateSignature || !InUnrealInstance)
	{
		return nullptr;
	}

	const PyTypeObject* PyType = FUPyWrapperTypeRegistry::Get().GetWrappedDelegateType(InDelegateSignature);
	FUPyWrapperDelegate* Result = CreateInstanceInternal(InUnrealInstance, PyType, [InUnrealInstance, &InOwnerContext, InConversionMethod, InProp](FUPyWrapperDelegate* InSelf)
	{
		return FUPyWrapperDelegate::Init(InSelf, InOwnerContext, InUnrealInstance, InProp, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);

	if (Result && PyErr_Occurred())
	{
		PyErr_Clear();
	}

	return Result;
}


FUPyWrapperMulticastDelegateFactory& FUPyWrapperMulticastDelegateFactory::Get()
{
	static FUPyWrapperMulticastDelegateFactory Instance;
	return Instance;
}

FUPyWrapperMulticastDelegate* FUPyWrapperMulticastDelegateFactory::CreateInstance(const UFunction* InDelegateSignature, FMulticastScriptDelegate* InUnrealInstance, void* InPropAddr, const FMulticastDelegateProperty* InProp, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InDelegateSignature)
	{
		return nullptr;
	}

	const PyTypeObject* PyType = FUPyWrapperTypeRegistry::Get().GetWrappedDelegateType(InDelegateSignature);
	FMulticastScriptDelegate* CacheKey = InUnrealInstance ? InUnrealInstance : reinterpret_cast<FMulticastScriptDelegate*>(InPropAddr);
	FUPyWrapperMulticastDelegate* Result = CreateInstanceInternal(CacheKey, PyType, [InUnrealInstance, InPropAddr, &InOwnerContext, InConversionMethod, InProp](FUPyWrapperMulticastDelegate* InSelf)
	{
		return FUPyWrapperMulticastDelegate::Init(InSelf, InOwnerContext, InUnrealInstance, InPropAddr, InProp, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);

	if (Result && PyErr_Occurred())
	{
		PyErr_Clear();
	}

	return Result;
}

FUPyWrapperArrayFactory& FUPyWrapperArrayFactory::Get()
{
	static FUPyWrapperArrayFactory Instance;
	return Instance;
}

FUPyWrapperArray* FUPyWrapperArrayFactory::CreateInstance(void* InUnrealInstance, const FArrayProperty* InProp, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InUnrealInstance)
	{
		return nullptr;
	}

	return CreateInstanceInternal(InUnrealInstance, &UPyWrapperArrayType, [InUnrealInstance, InProp, &InOwnerContext, InConversionMethod](FUPyWrapperArray* InSelf)
	{
		return FUPyWrapperArray::Init(InSelf, InOwnerContext, InProp, InUnrealInstance, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
}

FUPyWrapperFixedArrayFactory& FUPyWrapperFixedArrayFactory::Get()
{
	static FUPyWrapperFixedArrayFactory Instance;
	return Instance;
}

FUPyWrapperFixedArray* FUPyWrapperFixedArrayFactory::CreateInstance(void* InUnrealInstance, const FProperty* InProp, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InUnrealInstance)
	{
		return nullptr;
	}

	return CreateInstanceInternal(InUnrealInstance, &UPyWrapperFixedArrayType, [InUnrealInstance, InProp, &InOwnerContext, InConversionMethod](FUPyWrapperFixedArray* InSelf)
	{
		return FUPyWrapperFixedArray::Init(InSelf, InOwnerContext, InProp, InUnrealInstance, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
}

FUPyWrapperSetFactory& FUPyWrapperSetFactory::Get()
{
	static FUPyWrapperSetFactory Instance;
	return Instance;
}

FUPyWrapperSet* FUPyWrapperSetFactory::CreateInstance(void* InUnrealInstance, const FSetProperty* InProp, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InUnrealInstance)
	{
		return nullptr;
	}

	return CreateInstanceInternal(InUnrealInstance, &UPyWrapperSetType, [InUnrealInstance, InProp, &InOwnerContext, InConversionMethod](FUPyWrapperSet* InSelf)
	{
		return FUPyWrapperSet::Init(InSelf, InOwnerContext, InProp, InUnrealInstance, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
}

FUPyWrapperMapFactory& FUPyWrapperMapFactory::Get()
{
	static FUPyWrapperMapFactory Instance;
	return Instance;
}

FUPyWrapperMap* FUPyWrapperMapFactory::CreateInstance(void* InUnrealInstance, const FMapProperty* InProp, const FUPyWrapperOwnerContext& InOwnerContext, const EUPyConversionMethod InConversionMethod)
{
	if (!InUnrealInstance)
	{
		return nullptr;
	}

	return CreateInstanceInternal(InUnrealInstance, &UPyWrapperMapType, [InUnrealInstance, InProp, &InOwnerContext, InConversionMethod](FUPyWrapperMap* InSelf)
	{
		return FUPyWrapperMap::Init(InSelf, InOwnerContext, InProp, InUnrealInstance, InConversionMethod);
	}, InConversionMethod == EUPyConversionMethod::Copy || InConversionMethod == EUPyConversionMethod::Steal);
}

FUPyWrapperFieldPathFactory& FUPyWrapperFieldPathFactory::Get()
{
	static FUPyWrapperFieldPathFactory Instance;
	return Instance;
}

FUPyWrapperFieldPath* FUPyWrapperFieldPathFactory::CreateInstance(FFieldPath InUnrealInstance)
{
	// 默认都创建新的
	return CreateInstanceInternal(InUnrealInstance, &UPyWrapperFieldPathType, [InUnrealInstance](FUPyWrapperFieldPath* InSelf)
	{
		return FUPyWrapperFieldPath::Init(InSelf, InUnrealInstance);
	}, true);
}
