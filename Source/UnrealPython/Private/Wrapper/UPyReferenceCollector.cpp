#include "Wrapper/UPyReferenceCollector.h"

#include "Misc/ScopeLock.h"
#include "Wrapper/UPyWrapperArray.h"
#include "Wrapper/UPyWrapperDelegate.h"
#include "Wrapper/UPyWrapperFixedArray.h"
#include "Wrapper/UPyWrapperMap.h"
#include "Wrapper/UPyWrapperSet.h"
#include "Wrapper/UPyWrapperStruct.h"
#include "UObject/PropertyOptional.h"
#include "UObject/UnrealType.h"

FUPyReferenceCollector& FUPyReferenceCollector::Get()
{
	static FUPyReferenceCollector Instance;
	return Instance;
}

void FUPyReferenceCollector::AddWrappedInstance(FUPyWrapperBase* InInstance, EUPyWrappedInstanceKind InKind)
{
	if (!InInstance)
	{
		return;
	}

	FScopeLock ScopeLock(&WrappedInstancesLock);
	PythonWrappedInstances.Add(InInstance, InKind);
}

void FUPyReferenceCollector::RemoveWrappedInstance(FUPyWrapperBase* InInstance)
{
	if (!InInstance)
	{
		return;
	}

	FScopeLock ScopeLock(&WrappedInstancesLock);
	PythonWrappedInstances.Remove(InInstance);
}

void FUPyReferenceCollector::Shutdown()
{
	FScopeLock ScopeLock(&WrappedInstancesLock);
	PythonWrappedInstances.Reset();
}

void FUPyReferenceCollector::AddReferencedObjects(FReferenceCollector& InCollector)
{
	// Never acquire the Python GIL here: parallel UE GC runs AddReferencedObjects on worker
	// threads while the GameThread may already hold the GIL inside a C++ call that triggered GC.
	FScopeLock ScopeLock(&WrappedInstancesLock);
	if (PythonWrappedInstances.IsEmpty())
	{
		return;
	}

	for (const TPair<FUPyWrapperBase*, EUPyWrappedInstanceKind>& Entry : PythonWrappedInstances)
	{
		FUPyWrapperBase* WrappedInstance = Entry.Key;
		switch (Entry.Value)
		{
		case EUPyWrappedInstanceKind::Struct:
			{
				FUPyWrapperStruct* Self = reinterpret_cast<FUPyWrapperStruct*>(WrappedInstance);
				TObjectPtr<const UScriptStruct> ScriptStruct = Self->ScriptStruct;
				InCollector.AddReferencedObject(ScriptStruct);
				Self->ScriptStruct = ScriptStruct;
				if (Self->ScriptStruct && Self->StructInstance && !Self->OwnerContext.HasOwner())
				{
					AddReferencedObjectsFromStruct(InCollector, Self->ScriptStruct, Self->StructInstance);
				}
			}
			break;

		case EUPyWrappedInstanceKind::Array:
			{
				FUPyWrapperArray* Self = reinterpret_cast<FUPyWrapperArray*>(WrappedInstance);
				if (Self->ArrayProp && Self->ArrayInstance && !Self->OwnerContext.HasOwner())
				{
					Self->ArrayProp.AddReferencedObjects(InCollector);
					AddReferencedObjectsFromProperty(InCollector, Self->ArrayProp.Get(), Self->ArrayInstance);
				}
			}
			break;

		case EUPyWrappedInstanceKind::FixedArray:
			{
				FUPyWrapperFixedArray* Self = reinterpret_cast<FUPyWrapperFixedArray*>(WrappedInstance);
				if (Self->ArrayProp && Self->ArrayInstance && !Self->OwnerContext.HasOwner())
				{
					Self->ArrayProp.AddReferencedObjects(InCollector);
					AddReferencedObjectsFromProperty(InCollector, Self->ArrayProp.Get(), Self->ArrayInstance);
				}
			}
			break;

		case EUPyWrappedInstanceKind::Set:
			{
				FUPyWrapperSet* Self = reinterpret_cast<FUPyWrapperSet*>(WrappedInstance);
				if (Self->SetProp && Self->SetInstance && !Self->OwnerContext.HasOwner())
				{
					Self->SetProp.AddReferencedObjects(InCollector);
					AddReferencedObjectsFromProperty(InCollector, Self->SetProp.Get(), Self->SetInstance);
				}
			}
			break;

		case EUPyWrappedInstanceKind::Map:
			{
				FUPyWrapperMap* Self = reinterpret_cast<FUPyWrapperMap*>(WrappedInstance);
				if (Self->MapProp && Self->MapInstance && !Self->OwnerContext.HasOwner())
				{
					Self->MapProp.AddReferencedObjects(InCollector);
					AddReferencedObjectsFromProperty(InCollector, Self->MapProp.Get(), Self->MapInstance);
				}
			}
			break;

		case EUPyWrappedInstanceKind::Delegate:
			{
				FUPyWrapperDelegate* Self = reinterpret_cast<FUPyWrapperDelegate*>(WrappedInstance);
				if (Self->DelegateInstance)
				{
					if (UUPyCallableForDelegate* Callable = Cast<UUPyCallableForDelegate>(Self->DelegateInstance->GetUObjectEvenIfUnreachable()))
					{
						TObjectPtr<UUPyCallableForDelegate> CallablePtr = Callable;
						InCollector.AddReferencedObject(CallablePtr);
					}
				}
			}
			break;

		case EUPyWrappedInstanceKind::MulticastDelegate:
			{
				FUPyWrapperMulticastDelegate* Self = reinterpret_cast<FUPyWrapperMulticastDelegate*>(WrappedInstance);
				const FMulticastScriptDelegate* ScriptDelegate = Self->DelegateInstance;
				if (!ScriptDelegate && Self->DelegateProp && Self->PropAddr)
				{
					ScriptDelegate = Self->DelegateProp->GetMulticastDelegate(Self->PropAddr);
				}
				if (ScriptDelegate)
				{
					for (UObject* DelegateObject : ScriptDelegate->GetAllObjectsEvenIfUnreachable())
					{
						if (UUPyCallableForDelegate* Callable = Cast<UUPyCallableForDelegate>(DelegateObject))
						{
							TObjectPtr<UUPyCallableForDelegate> CallablePtr = Callable;
							InCollector.AddReferencedObject(CallablePtr);
						}
					}
				}
			}
			break;
		}
	}
}

FString FUPyReferenceCollector::GetReferencerName() const
{
	return TEXT("FUPyReferenceCollector");
}

void FUPyReferenceCollector::AddReferencedObjectsFromStruct(FReferenceCollector& InCollector, const UStruct* InStruct, void* InStructAddr)
{
	bool bUnused = false;
	AddReferencedObjectsFromStructInternal(InCollector, InStruct, InStructAddr, bUnused);
}

void FUPyReferenceCollector::AddReferencedObjectsFromProperty(FReferenceCollector& InCollector, const FProperty* InProp, void* InBaseAddr)
{
	bool bUnused = false;
	AddReferencedObjectsFromPropertyInternal(InCollector, InProp, InBaseAddr, bUnused);
}

void FUPyReferenceCollector::AddReferencedObjectsFromStructInternal(FReferenceCollector& InCollector, const UStruct* InStruct, void* InStructAddr, bool& OutValueChanged)
{
	if (!InStruct || !InStructAddr)
	{
		return;
	}

	for (TFieldIterator<const FProperty> PropIt(InStruct); PropIt; ++PropIt)
	{
		AddReferencedObjectsFromPropertyInternal(InCollector, *PropIt, InStructAddr, OutValueChanged);
	}

	// Native structs such as FInstancedStruct track UObject references through
	// ICppStructOps::AddStructReferencedObjects rather than reflected FProperties.
	for (const UStruct* StructWalk = InStruct; StructWalk; StructWalk = StructWalk->GetSuperStruct())
	{
		if (const UScriptStruct* ScriptStruct = Cast<UScriptStruct>(StructWalk))
		{
			if (UScriptStruct::ICppStructOps* CppStructOps = ScriptStruct->GetCppStructOps())
			{
				if (CppStructOps->HasAddStructReferencedObjects())
				{
					if (auto AddStructReferencedObjectsFn = CppStructOps->AddStructReferencedObjects())
					{
						AddStructReferencedObjectsFn(InStructAddr, InCollector);
					}
				}
				break;
			}
		}
	}
}

void FUPyReferenceCollector::AddReferencedObjectsFromPropertyInternal(FReferenceCollector& InCollector, const FProperty* InProp, void* InBaseAddr, bool& OutValueChanged)
{
	if (const FObjectProperty* ObjectProp = CastField<FObjectProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			void* ValuePtr = ObjectProp->ContainerPtrToValuePtr<void>(InBaseAddr, ArrayIndex);
			UObject* CurrentValue = ObjectProp->GetObjectPropertyValue(ValuePtr);
			if (CurrentValue)
			{
				TObjectPtr<UObject> NewValue = CurrentValue;
				InCollector.AddReferencedObject(NewValue);
				if (NewValue != CurrentValue)
				{
					OutValueChanged = true;
					ObjectProp->SetObjectPropertyValue(ValuePtr, NewValue);
				}
			}
		}
		return;
	}

	if (const FInterfaceProperty* InterfaceProp = CastField<FInterfaceProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			void* ValuePtr = InterfaceProp->ContainerPtrToValuePtr<void>(InBaseAddr, ArrayIndex);
			UObject* CurrentValue = InterfaceProp->GetPropertyValue(ValuePtr).GetObject();
			if (CurrentValue)
			{
				TObjectPtr<UObject> NewValue = CurrentValue;
				InCollector.AddReferencedObject(NewValue);
				if (NewValue != CurrentValue)
				{
					OutValueChanged = true;
					InterfaceProp->SetPropertyValue(ValuePtr, FScriptInterface(NewValue, NewValue ? NewValue->GetInterfaceAddress(InterfaceProp->InterfaceClass) : nullptr));
				}
			}
		}
		return;
	}

	if (const FStructProperty* StructProp = CastField<FStructProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			AddReferencedObjectsFromStructInternal(InCollector, StructProp->Struct, StructProp->ContainerPtrToValuePtr<void>(InBaseAddr, ArrayIndex), OutValueChanged);
		}
		return;
	}

	if (const FDelegateProperty* DelegateProp = CastField<FDelegateProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			FScriptDelegate* Value = DelegateProp->GetPropertyValuePtr(DelegateProp->ContainerPtrToValuePtr<void>(InBaseAddr, ArrayIndex));
			if (UUPyCallableForDelegate* Callable = Cast<UUPyCallableForDelegate>(Value->GetUObjectEvenIfUnreachable()))
			{
				TObjectPtr<UUPyCallableForDelegate> CallablePtr = Callable;
				InCollector.AddReferencedObject(CallablePtr);
			}
		}
		return;
	}

	if (const FMulticastDelegateProperty* MulticastProp = CastField<FMulticastDelegateProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			if (const FMulticastScriptDelegate* Value = MulticastProp->GetMulticastDelegate(MulticastProp->ContainerPtrToValuePtr<void>(InBaseAddr, ArrayIndex)))
			{
				for (UObject* DelegateObject : Value->GetAllObjectsEvenIfUnreachable())
				{
					if (UUPyCallableForDelegate* Callable = Cast<UUPyCallableForDelegate>(DelegateObject))
					{
						TObjectPtr<UUPyCallableForDelegate> CallablePtr = Callable;
						InCollector.AddReferencedObject(CallablePtr);
					}
				}
			}
		}
		return;
	}

	if (const FArrayProperty* ArrayProp = CastField<FArrayProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			FScriptArrayHelper_InContainer ArrayHelper(ArrayProp, InBaseAddr, ArrayIndex);
			for (int32 ElementIndex = 0; ElementIndex < ArrayHelper.Num(); ++ElementIndex)
			{
				AddReferencedObjectsFromPropertyInternal(InCollector, ArrayProp->Inner, ArrayHelper.GetRawPtr(ElementIndex), OutValueChanged);
			}
		}
		return;
	}

	if (const FSetProperty* SetProp = CastField<FSetProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			bool bSetValuesChanged = false;
			FScriptSetHelper_InContainer SetHelper(SetProp, InBaseAddr, ArrayIndex);
			for (FScriptSetHelper::FIterator It(SetHelper); It; ++It)
			{
				AddReferencedObjectsFromPropertyInternal(InCollector, SetHelper.GetElementProperty(), SetHelper.GetElementPtr(It), bSetValuesChanged);
			}
			if (bSetValuesChanged)
			{
				OutValueChanged = true;
				SetHelper.Rehash();
			}
		}
		return;
	}

	if (const FMapProperty* MapProp = CastField<FMapProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			bool bMapKeysChanged = false;
			bool bMapValuesChanged = false;
			FScriptMapHelper_InContainer MapHelper(MapProp, InBaseAddr, ArrayIndex);
			for (FScriptMapHelper::FIterator It(MapHelper); It; ++It)
			{
				AddReferencedObjectsFromPropertyInternal(InCollector, MapHelper.GetKeyProperty(), MapHelper.GetPairPtr(It), bMapKeysChanged);
				AddReferencedObjectsFromPropertyInternal(InCollector, MapHelper.GetValueProperty(), MapHelper.GetPairPtr(It), bMapValuesChanged);
			}
			if (bMapKeysChanged || bMapValuesChanged)
			{
				OutValueChanged = true;
				if (bMapKeysChanged)
				{
					MapHelper.Rehash();
				}
			}
		}
		return;
	}

	if (const FOptionalProperty* OptionalProp = CastField<FOptionalProperty>(InProp))
	{
		for (int32 ArrayIndex = 0; ArrayIndex < InProp->ArrayDim; ++ArrayIndex)
		{
			void* ValuePtr = OptionalProp->ContainerPtrToValuePtr<void>(InBaseAddr, ArrayIndex);
			if (OptionalProp->IsSet(ValuePtr))
			{
				AddReferencedObjectsFromPropertyInternal(InCollector, OptionalProp->GetValueProperty(), OptionalProp->GetValuePointerForReadOrReplace(ValuePtr), OutValueChanged);
			}
		}
	}
}
