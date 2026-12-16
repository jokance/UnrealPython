
#include "Subclassing/UPyGeneratedStruct.h"
#include "Core/UPyGIL.h"
#include "Core/UPyCore.h"
#include "Wrapper/UPyWrapperTypeRegistry.h"
#include "Wrapper/UPyWrapperTypeFactory.h"
#include "StructUtils/UserDefinedStruct.h"

namespace
{
	void ApplyStructPythonMetaData(PyObject* InMetaData, UStruct* InStruct)
	{
#if WITH_METADATA
		if (InMetaData && PyDict_Check(InMetaData))
		{
			PyObject* MetaDataKey = nullptr;
			PyObject* MetaDataValue = nullptr;
			Py_ssize_t MetaDataIndex = 0;
			while (PyDict_Next(InMetaData, &MetaDataIndex, &MetaDataKey, &MetaDataValue))
			{
				const FString MetaDataKeyStr = UPyUtil::PyObjectToUEString(MetaDataKey);
				const FString MetaDataValueStr = UPyUtil::PyObjectToUEString(MetaDataValue);
				InStruct->SetMetaData(*MetaDataKeyStr, *MetaDataValueStr);
			}
		}
#endif
	}

	bool ConvertStructOptionalBool(PyObject* InObj, bool& OutValue, bool& bOutHasValue, const TCHAR* InErrorCtxt, const TCHAR* InParameterName)
	{
		bOutHasValue = false;
		if (!InObj || InObj == Py_None)
		{
			return true;
		}
		if (!UPyConversion::Nativize(InObj, OutValue))
		{
			UPyUtil::SetPythonError(PyExc_TypeError, InErrorCtxt, *FString::Printf(TEXT("Failed to convert parameter '%s' to a bool (expected 'None' or 'bool')"), InParameterName));
			return false;
		}
		bOutHasValue = true;
		return true;
	}
}

PyTypeObject UPyUStructDecoratorType = {
	PyVarObject_HEAD_INIT(nullptr, 0)
	"UPyUStructDecorator", /* tp_name */
	sizeof(FUPyUStructDecorator), /* tp_basicsize */
};

void InitializeUPyUStructDecorator(UPyGenUtil::FNativePythonModule& ModuleInfo)
{
	PyTypeObject* PyType = &UPyUStructDecoratorType;
	PyType->tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_HAVE_GC;
	PyType->tp_new = (newfunc)FUPyUStructDecorator::New;
	PyType->tp_dealloc = (destructor)FUPyUStructDecorator::Dealloc;
	PyType->tp_init = (initproc)FUPyUStructDecorator::Init;
	PyType->tp_call = (ternaryfunc)FUPyUStructDecorator::Call;
	PyType->tp_traverse = (traverseproc)FUPyUStructDecorator::GCTraverse;
	PyType->tp_clear = (inquiry)FUPyUStructDecorator::GCClear;
	PyType->tp_alloc = PyType_GenericAlloc;
	PyType->tp_free = PyObject_GC_Del;

	if (PyType_Ready(PyType) == 0)
	{
		ModuleInfo.AddType(PyType);
	}
}

PyObject* PyCallGenerateStruct(PyObject* InSelf, PyObject* InArgs, PyObject* InKwds)
{
	PyObject* PyObj = nullptr;
	if (!PyArg_ParseTuple(InArgs, "O:GenerateStruct ", &PyObj))
	{
		return nullptr;
	}
	check(PyObj);

	if (!PyType_Check(PyObj))
	{
		UPyUtil::SetPythonError(PyExc_TypeError, TEXT("GenerateStruct "), *FString::Printf(TEXT("Parameter must be a 'type' not '%s'"), *UPyUtil::GetFriendlyTypename(PyObj)));
		return nullptr;
	}

	PyTypeObject* PyType = (PyTypeObject*)PyObj;
	if (!PyType_IsSubtype(PyType, &UPyWrapperStructType))
	{
		UPyUtil::SetPythonError(PyExc_Exception, TEXT("GenerateStruct "), *FString::Printf(TEXT("Type '%s' does not derive from an Unreal struct type"), *UPyUtil::GetFriendlyTypename(PyType)));
		return nullptr;
	}

	// We only need to generate structs for types that are not already registered.
	const bool bNeedsGeneration = !FUPyWrapperTypeRegistry::Get().FindStruct(PyType);
	const FUPyUStructDefinitionOptions* DefinitionOptions = PyObject_TypeCheck(InSelf, &UPyUStructDecoratorType) ? &((FUPyUStructDecorator*)InSelf)->Options : nullptr;
	PyTypeObject* ResultPyType = PyType;
	if (bNeedsGeneration)
	{
		const UUPyGeneratedStruct* GeneratedStruct = UUPyGeneratedStruct::GenerateStruct(PyType, DefinitionOptions);
		if (!GeneratedStruct)
		{
			UPyUtil::SetPythonError(PyExc_Exception, TEXT("GenerateStruct "), *FString::Printf(TEXT("Failed to generate an Unreal struct for the Python type '%s'"), *UPyUtil::GetFriendlyTypename(PyType)));
			return nullptr;
		}

		// A hot reload keeps the existing struct, and with it the existing Python type, when the definition did not change
		ResultPyType = GeneratedStruct->GetPythonType();

		Py_BEGIN_ALLOW_THREADS
		FUPyWrapperTypeReinstancer::Get().ProcessPending();
		Py_END_ALLOW_THREADS
	}

	Py_INCREF(ResultPyType);
	return (PyObject*)ResultPyType;
}

class FUPythonGeneratedStructBuilder
{
public:
	FUPythonGeneratedStructBuilder(UScriptStruct* InSuperStruct, PyTypeObject* InPyType, const FUPyUStructDefinitionOptions* InOptions = nullptr, PyTypeObject* InReloadPreviousPyType = nullptr)
		: StructName()
		, PyType(InPyType)
		, Options(InOptions)
		, ReloadPreviousPyType(InReloadPreviousPyType)
		, OldStruct(nullptr)
		, NewStruct(nullptr)
	{
		UObject* StructOuter = nullptr;
		UPyUtil::GetGeneratedTypeOuterAndName(PyType, StructOuter, StructName);

		// Find any existing struct with the name we want to use
		OldStruct = FindObject<UUPyGeneratedStruct>(StructOuter, *StructName);

		// Create a new struct with a temporary name; we will rename it as part of Finalize
		const FString NewStructName = MakeUniqueObjectName(StructOuter, UUPyGeneratedStruct::StaticClass(), *FString::Printf(TEXT("%s_NEWINST"), *StructName)).ToString();
		NewStruct = NewObject<UUPyGeneratedStruct>(StructOuter, *NewStructName, RF_Public | RF_Transient);
		ApplyDefinitionOptions();
		NewStruct->SetSuperStruct(InSuperStruct);
	}

	~FUPythonGeneratedStructBuilder()
	{
		// If NewStruct is still set at this point, if means Finalize wasn't called and we should destroy the partially built struct
		if (NewStruct)
		{
			NewStruct->PrepareCppStructOps();
			NewStruct->ClearFlags(RF_Public | RF_Standalone);
			NewStruct->MarkAsGarbage();
			NewStruct = nullptr;
		}
	}

	UUPyGeneratedStruct* Finalize(FUPyObjectPtr InPyPostInitFunction)
	{
		// Set the post-init function
		NewStruct->PyPostInitFunction = InPyPostInitFunction;

		// Replace the definitions with real descriptors
		if (!RegisterDescriptors())
		{
			return nullptr;
		}

		// Let Python know that we've changed its type
		PyType_Modified(PyType);

		// Build a complete list of init params for this struct
		TArray<UPyGenUtil::FGeneratedWrappedMethodParameter> StructInitParams;
		// if (const FPyWrapperStructMetaData* SuperMetaData = FPyWrapperStructMetaData::GetMetaData(PyType->tp_base))
		// {
		// 	StructInitParams = SuperMetaData->InitParams;
		// }
		for (const TSharedPtr<UPyGenUtil::FPropertyDef>& PropDef : NewStruct->PropertyDefs)
		{
			if (!PropDef->GeneratedWrappedGetSet.Prop.DeprecationMessage.IsSet())
			{
				UPyGenUtil::FGeneratedWrappedMethodParameter& StructInitParam = StructInitParams.AddDefaulted_GetRef();
				StructInitParam.ParamName = PropDef->GeneratedWrappedGetSet.GetSetName;
				StructInitParam.ParamProp = PropDef->GeneratedWrappedGetSet.Prop.Prop;
				StructInitParam.ParamDefaultValue = FString();
			}
		}

		// We can no longer fail, so prepare the old struct for removal and set the correct name on the new struct
		if (OldStruct)
		{
			PrepareOldStructForReinstancing();
		}

		NewStruct->StructRedirector = UPyUtil::CreatePythonTypeLegacyRedirector(UPyUtil::GetCleanTypename(PyType), FTopLevelAssetPath(NewStruct->GetOuter()->GetFName(), *StructName));
		if (NewStruct->StructRedirector)
		{
			NewStruct->StructRedirector->DestinationObject = NewStruct;
		}
		NewStruct->Rename(*StructName, nullptr, REN_DontCreateRedirectors);
		ApplyDefinitionOptions();

		// Finalize the struct
		NewStruct->Bind();
		NewStruct->StaticLink(true);

		// Add the object meta-data to the type
		// todo(hzn): meta data
		// NewStruct->PyMetaData.Struct = NewStruct;
		// NewStruct->PyMetaData.InitParams = MoveTemp(StructInitParams);
		// FPyWrapperStructMetaData::SetMetaData(PyType, &NewStruct->PyMetaData);

		// Map the Unreal struct to the Python type
		NewStruct->PyType = FUPyTypeObjectPtr::NewReference(PyType);
		FUPyWrapperTypeRegistry::Get().RegisterWrappedStructType(NewStruct, PyType);

		// Re-instance the old struct
		if (OldStruct)
		{
			FUPyWrapperTypeReinstancer::Get().AddPendingStruct(OldStruct, NewStruct);
		}

		// Null the NewStruct pointer so the destructor doesn't kill it
		UUPyGeneratedStruct* FinalizedStruct = NewStruct;
		NewStruct = nullptr;
		return FinalizedStruct;
	}

#if WITH_EDITOR
	/**
	 * Keep the struct that a hot reload re-created as a new Python type, or reject the reload when that is not possible: a hot reload never
	 * regenerates a struct that is in use. The kept struct keeps its Python type, its instances, and its _post_init callable; that is published
	 * on the new Python type for the hot reloader, which makes it run the reloaded code only once the whole module ran.
	 * The struct built for the comparison is discarded either way, and collected by the next regular garbage collection.
	 * Returns null with a Python error set when the reload is rejected.
	 */
	UUPyGeneratedStruct* RetainOldStruct(const FUPyObjectPtr& InPyPostInitFunction)
	{
		const bool bWasGenerated = OldStruct && OldStruct->PyType.GetPtr() == ReloadPreviousPyType && !OldStruct->HasAnyFlags(RF_NewerVersionExists);
		const FString Difference = bWasGenerated ? DescribeDifferenceFromOldStruct(InPyPostInitFunction) : FString(TEXT("it was not declared with ue.ustruct before"));

		// The struct built for the comparison stays visible to code that iterates types until garbage collection runs.
		// Leave it as complete as a struct replaced by a newer version.
		NewStruct->Bind();
		NewStruct->StaticLink(true);

		if (!Difference.IsEmpty())
		{
			UPyGenUtil::RejectReload(PyType, FString::Printf(TEXT("the definition of Unreal struct '%s' changed: %s"), *StructName, *Difference));
			return nullptr;
		}

		TArray<TPair<PyObject*, PyObject*>> FunctionPairs;
		if (OldStruct->PyPostInitFunction)
		{
			FunctionPairs.Emplace(OldStruct->PyPostInitFunction.GetPtr(), InPyPostInitFunction.GetPtr());
		}
		if (!UPyGenUtil::SetReloadFunctions(PyType, FunctionPairs) || !UPyGenUtil::SetReloadKeptType(PyType, ReloadPreviousPyType))
		{
			return nullptr;
		}

		UE_LOG(LogUnrealPython, Verbose, TEXT("Kept the Unreal struct '%s' because its definition did not change."), *StructName);
		return OldStruct;
	}

	/**
	 * Re-create the generated struct that has this struct's name, if any: a type of a module that is not reloading, made while another module
	 * reloads, has no other previous version. Returns the Python type of that struct, or null.
	 */
	PyTypeObject* MatchOldStructByName()
	{
		ReloadPreviousPyType = OldStruct && !OldStruct->HasAnyFlags(RF_NewerVersionExists) ? OldStruct->PyType.GetPtr() : nullptr;
		return ReloadPreviousPyType;
	}

	/**
	 * Whether a hot reload can add this struct: it cannot when a generated struct already has its name, since generating it would replace
	 * that struct. Rejects the reload, with a Python error set, when it cannot.
	 */
	bool CanAddStructForReload()
	{
		if (!OldStruct && !UPyGenUtil::IsLegacyTypeNameInUse(PyType, FTopLevelAssetPath(NewStruct->GetOuter()->GetFName(), *StructName)))
		{
			return true;
		}

		// Leave the discarded struct as complete as a struct replaced by a newer version (see RetainOldStruct)
		NewStruct->Bind();
		NewStruct->StaticLink(true);

		UPyGenUtil::RejectReloadNameInUse(PyType, TEXT("struct"), StructName);
		return false;
	}
#endif

	bool CreatePropertyFromDefinition(const FString& InFieldName, FUPyFPropertyDef* InPyPropDef)
	{
		UScriptStruct* SuperStruct = Cast<UScriptStruct>(NewStruct->GetSuperStruct());

		// Resolve the property name to match any previously exported properties from the parent type
		const FName PropName = *InFieldName; // FPyWrapperStructMetaData::ResolvePropertyName(PyType->tp_base, *InFieldName);
		if (SuperStruct && SuperStruct->FindPropertyByName(PropName))
		{
			UPyUtil::SetPythonError(PyExc_Exception, PyType, *FString::Printf(TEXT("Property '%s' (%s) cannot override a property from the base type"), *InFieldName, *UPyUtil::GetFriendlyTypename(InPyPropDef->PropType)));
			return false;
		}

		// Structs cannot support getter/setter functions (or any functions)
		if (!InPyPropDef->GetterFuncName.IsEmpty() || !InPyPropDef->SetterFuncName.IsEmpty())
		{
			UPyUtil::SetPythonError(PyExc_Exception, PyType, *FString::Printf(TEXT("Struct property '%s' (%s) has a getter or setter, which is not supported on structs"), *InFieldName, *UPyUtil::GetFriendlyTypename(InPyPropDef->PropType)));
			return false;
		}
		if (InPyPropDef->bReplicated || InPyPropDef->bRepNotify)
		{
			UPyUtil::SetPythonError(PyExc_Exception, PyType, *FString::Printf(TEXT("Struct property '%s' (%s) cannot use 'Replicated' or 'RepNotify'; network replication is only supported on generated classes"), *InFieldName, *UPyUtil::GetFriendlyTypename(InPyPropDef->PropType)));
			return false;
		}

		// Create the property from its definition
		FProperty* Prop = UPyUtil::CreateProperty(InPyPropDef->PropType, 1, NewStruct, PropName);
		if (!Prop)
		{
			UPyUtil::SetPythonError(PyExc_Exception, PyType, *FString::Printf(TEXT("Failed to create property for '%s' (%s)"), *InFieldName, *UPyUtil::GetFriendlyTypename(InPyPropDef->PropType)));
			return false;
		}
		Prop->PropertyFlags |= (CPF_Edit | CPF_BlueprintVisible);
		FUPyFPropertyDef::ApplyMetaData(InPyPropDef, Prop);
		NewStruct->AddCppProperty(Prop);

		// Build the definition data for the new property accessor
		UPyGenUtil::FPropertyDef& PropDef = *NewStruct->PropertyDefs.Add_GetRef(MakeShared<UPyGenUtil::FPropertyDef>());
		PropDef.GeneratedWrappedGetSet.GetSetName = UPyGenUtil::TCHARToUTF8Buffer(*InFieldName);
		PropDef.GeneratedWrappedGetSet.GetSetDoc = UPyGenUtil::TCHARToUTF8Buffer(*FString::Printf(TEXT("type: %s\n%s"), *UPyGenUtil::GetPropertyPythonType(Prop), *UPyGenUtil::GetFieldTooltip(Prop)));
		PropDef.GeneratedWrappedGetSet.Prop.SetProperty(Prop);
		PropDef.GeneratedWrappedGetSet.GetCallback = (getter)&FUPyWrapperStruct::Getter_Impl;
		PropDef.GeneratedWrappedGetSet.SetCallback = (setter)&FUPyWrapperStruct::Setter_Impl;
		PropDef.GeneratedWrappedGetSet.ToPython(PropDef.PyGetSet);

		return true;
	}

private:
	void ApplyDefinitionOptions()
	{
		const bool bBlueprintType = Options && Options->bHasBlueprintType ? Options->bBlueprintType : true;
		const bool bNotBlueprintType = Options && Options->bHasNotBlueprintType && Options->bNotBlueprintType;

#if WITH_METADATA
		NewStruct->SetMetaData(TEXT("DisplayName"), *UPyUtil::GetGeneratedTypeDisplayName(PyType));
		if (bBlueprintType && !bNotBlueprintType)
		{
			NewStruct->SetMetaData(TEXT("BlueprintType"), TEXT("true"));
		}
		else
		{
			NewStruct->SetMetaData(TEXT("NotBlueprintType"), TEXT("true"));
		}
		if (Options)
		{
			ApplyStructPythonMetaData(Options->MetaData, NewStruct);
		}
#endif
	}

	bool RegisterDescriptors()
	{
		for (const TSharedPtr<UPyGenUtil::FPropertyDef>& PropDef : NewStruct->PropertyDefs)
		{
			FUPyObjectPtr GetSetDesc = FUPyObjectPtr::StealReference(PyDescr_NewGetSet(PyType, &PropDef->PyGetSet));
			if (!GetSetDesc)
			{
				UPyUtil::SetPythonError(PyExc_Exception, PyType, *FString::Printf(TEXT("Failed to create descriptor for '%s'"), UTF8_TO_TCHAR(PropDef->PyGetSet.name)));
				return false;
			}
			if (PyDict_SetItemString(PyType->tp_dict, PropDef->PyGetSet.name, GetSetDesc) != 0)
			{
				UPyUtil::SetPythonError(PyExc_Exception, PyType, *FString::Printf(TEXT("Failed to assign descriptor for '%s'"), UTF8_TO_TCHAR(PropDef->PyGetSet.name)));
				return false;
			}
		}

		return true;
	}

#if WITH_EDITOR
	/** Describe how the new struct's definition differs from the old one (empty when it does not) */
	FString DescribeDifferenceFromOldStruct(const FUPyObjectPtr& InPyPostInitFunction) const
	{
		if (NewStruct->GetSuperStruct() != OldStruct->GetSuperStruct())
		{
			return TEXT("the parent struct changed");
		}
		if (!UPyGenUtil::HaveSameMetaData(NewStruct, OldStruct))
		{
			return TEXT("the struct options changed");
		}

		FString Difference;
		if (!UPyGenUtil::HaveSameProperties(NewStruct, OldStruct, Difference))
		{
			return Difference;
		}
		if (!UPyGenUtil::HaveSamePropertyNames(NewStruct->PropertyDefs, OldStruct->PropertyDefs))
		{
			return TEXT("a property was renamed");
		}

		const bool bHadPostInit = OldStruct->PyPostInitFunction.IsValid();
		if (bHadPostInit != InPyPostInitFunction.IsValid() || (bHadPostInit && !UPyGenUtil::CanRunReloadedFunction(OldStruct->PyPostInitFunction, InPyPostInitFunction)))
		{
			return TEXT("_post_init was added, removed, or is now defined by another struct");
		}

		return FString();
	}
#endif

	void PrepareOldStructForReinstancing()
	{
		check(OldStruct);

		const FString OldStructName = MakeUniqueObjectName(OldStruct->GetOuter(), OldStruct->GetClass(), *FString::Printf(TEXT("%s_REINST"), *OldStruct->GetName())).ToString();
		OldStruct->SetFlags(RF_NewerVersionExists);
		OldStruct->ClearFlags(RF_Public | RF_Standalone);
		OldStruct->Rename(*OldStructName, nullptr, REN_DontCreateRedirectors);
		OldStruct->UnregisterGeneratedType();
	}

	FString StructName;
	PyTypeObject* PyType;
	const FUPyUStructDefinitionOptions* Options;
	/** Python type that a hot reload is re-creating (null outside a hot reload) */
	PyTypeObject* ReloadPreviousPyType;
	UUPyGeneratedStruct* OldStruct;
	UUPyGeneratedStruct* NewStruct;
};


void UUPyGeneratedStruct::AddReferencedObjects(UObject* InThis, FReferenceCollector& Collector)
{
	Super::AddReferencedObjects(InThis, Collector);

	UUPyGeneratedStruct* This = CastChecked<UUPyGeneratedStruct>(InThis);
	Collector.AddReferencedObject(This->StructRedirector, This);
}

void UUPyGeneratedStruct::PostRename(UObject* OldOuter, const FName OldName)
{
	Super::PostRename(OldOuter, OldName);

	if (PyType)
	{
		FUPyWrapperTypeRegistry::Get().UnregisterWrappedStructType(this);
		FUPyWrapperTypeRegistry::Get().RegisterWrappedStructType(this, PyType);
	}
}

const UScriptStruct* UUPyGeneratedStruct::GetNativeSuperStruct() const
{
	for (const UStruct* Current = GetSuperStruct(); Current; Current = Current->GetSuperStruct())
	{
		if (const UScriptStruct* ScriptStruct = Cast<UScriptStruct>(Current))
		{
			if (ScriptStruct->GetCppStructOps())
			{
				return ScriptStruct;
			}
		}
	}
	return nullptr;
}

void UUPyGeneratedStruct::Link(FArchive& Ar, bool bRelinkExistingProperties)
{
	Super::Link(Ar, bRelinkExistingProperties);

	if (const UScriptStruct* NativeSuper = GetNativeSuperStruct())
	{
		if (const ICppStructOps* NativeOps = NativeSuper->GetCppStructOps())
		{
			if (!NativeOps->HasZeroConstructor())
			{
				StructFlags = EStructFlags(StructFlags & ~STRUCT_ZeroConstructor);
			}
			if (NativeOps->HasDestructor())
			{
				StructFlags = EStructFlags(StructFlags & ~STRUCT_NoDestructor);
			}
			if (!NativeOps->IsPlainOldData())
			{
				StructFlags = EStructFlags(StructFlags & ~STRUCT_IsPlainOldData);
			}
		}
	}

	if (PyPostInitFunction.IsValid())
	{
		StructFlags = EStructFlags(StructFlags & ~STRUCT_ZeroConstructor);
	}
}

void UUPyGeneratedStruct::InitializeStruct(void* Dest, int32 ArrayDim) const
{
	if (const UScriptStruct* NativeSuper = GetNativeSuperStruct())
	{
		uint8* DestBytes = static_cast<uint8*>(Dest);
		check(DestBytes);
		const int32 Stride = GetStructureSize();
		FMemory::Memzero(DestBytes, ArrayDim * Stride);

		ICppStructOps* NativeOps = NativeSuper->GetCppStructOps();
		const int32 InitializedSize = NativeOps->GetSize();
		if (!NativeOps->HasZeroConstructor())
		{
			for (int32 ArrayIndex = 0; ArrayIndex < ArrayDim; ++ArrayIndex)
			{
				void* PropertyDest = DestBytes + ArrayIndex * Stride;
				checkf(IsAligned(PropertyDest, NativeOps->GetAlignment()),
					TEXT("Destination address for property does not match requirement of %d byte alignment for %s"),
					NativeOps->GetAlignment(),
					*GetPathNameSafe(this));
				NativeOps->Construct(PropertyDest);
			}
		}

		if (PropertiesSize > InitializedSize)
		{
			bool bHitBase = false;
			for (FProperty* Property = PropertyLink; Property && !bHitBase; Property = Property->PropertyLinkNext)
			{
				if (!Property->IsInContainer(InitializedSize))
				{
					for (int32 ArrayIndex = 0; ArrayIndex < ArrayDim; ++ArrayIndex)
					{
						Property->InitializeValue_InContainer(DestBytes + ArrayIndex * Stride);
					}
				}
				else
				{
					bHitBase = true;
				}
			}
		}
	}
	else
	{
		Super::InitializeStruct(Dest, ArrayDim);
	}

	if (!PyPostInitFunction || HasAnyFlags(RF_NewerVersionExists) || !Py_IsInitialized())
	{
		return;
	}

	// Execute Python code within this block
	{
		FUPyScopedGIL GIL;

		if (PyPostInitFunction)
		{
			TGuardValue<bool> IsRunningUserScriptGuard(UE::UnrealPython::Private::GIsRunningUserScript, true);

			const int32 Stride = GetStructureSize();
			for (int32 ArrIndex = 0; ArrIndex < ArrayDim; ++ArrIndex)
			{
				void* StructInstance = static_cast<uint8*>(Dest) + (ArrIndex * Stride);
				FUPyObjectPtr PySelf = FUPyObjectPtr::StealReference((PyObject*)FUPyWrapperStructFactory::Get().CreateInstance((UUPyGeneratedStruct*)this, StructInstance, FUPyWrapperOwnerContext(Py_None), EUPyConversionMethod::Reference));
				if (PySelf)
				{
					ON_SCOPE_EXIT
					{
						// Always invalidate the temporary non-owning wrapper before returning so escaped
						// references cannot dangle or alias the caller's struct memory.
						FUPyWrapperStruct::Deinit(reinterpret_cast<FUPyWrapperStruct*>(PySelf.GetPtr()));
					};

					if (ensureAlwaysMsgf(PySelf->ob_type == PyType, TEXT("Struct instance (struct: %s) had an unexpected PyType when calling InitializeStruct! Self is '%s' but we expected '%s'"), *GetPathName(), *UPyUtil::GetFriendlyTypename(PySelf), *UPyUtil::GetFriendlyTypename(PyType)))
					{
						FUPyObjectPtr PyArgs = FUPyObjectPtr::StealReference(PyTuple_New(1));
						Py_INCREF(PySelf.GetPtr());
						PyTuple_SetItem(PyArgs, 0, PySelf.GetPtr()); // SetItem steals the reference

						FUPyObjectPtr Result = FUPyObjectPtr::StealReference(PyObject_CallObject((PyObject*)PyPostInitFunction.GetPtr(), PyArgs));
						if (!Result)
						{
							UPyUtil::ReThrowPythonError();
						}
					}
				}
			}
		}
	}
}

void UUPyGeneratedStruct::DestroyStruct(void* Dest, int32 ArrayDim) const
{
	if (StructFlags & (STRUCT_IsPlainOldData | STRUCT_NoDestructor))
	{
		return;
	}

	if (const UScriptStruct* NativeSuper = GetNativeSuperStruct())
	{
		uint8* Data = static_cast<uint8*>(Dest);
		const int32 Stride = GetStructureSize();
		ICppStructOps* NativeOps = NativeSuper->GetCppStructOps();
		const int32 ClearedSize = NativeOps->GetSize();

		if (PropertiesSize > ClearedSize)
		{
			bool bHitBase = false;
			for (FProperty* P = DestructorLink; P && !bHitBase; P = P->DestructorLinkNext)
			{
				if (!P->IsInContainer(ClearedSize))
				{
					if (!P->HasAnyPropertyFlags(CPF_NoDestructor))
					{
						for (int32 ArrayIndex = 0; ArrayIndex < ArrayDim; ++ArrayIndex)
						{
							P->DestroyValue_InContainer(Data + ArrayIndex * Stride);
						}
					}
				}
				else
				{
					bHitBase = true;
				}
			}
		}

		if (NativeOps->HasDestructor())
		{
			for (int32 ArrayIndex = 0; ArrayIndex < ArrayDim; ++ArrayIndex)
			{
				NativeOps->Destruct(Data + ArrayIndex * Stride);
			}
		}
	}
	else
	{
		Super::DestroyStruct(Dest, ArrayDim);
	}
}

uint32 UUPyGeneratedStruct::GetStructTypeHash(const void* Src) const
{
	return UUserDefinedStruct::GetUserDefinedStructTypeHash(Src, this);
}

void UUPyGeneratedStruct::BeginDestroy()
{
	ReleasePythonResources();
	Super::BeginDestroy();
}

void UUPyGeneratedStruct::ReleasePythonResources()
{
	// This may be called after Python has already shut down
	if (Py_IsInitialized())
	{
		FUPyScopedGIL GIL;
		UnregisterGeneratedType();
		UPyGenUtil::RetirePropertyDefs(PropertyDefs, PyType.GetPtr());
		PyType.Reset();
		PyPostInitFunction.Reset();
	}
	else
	{
		// Release ownership if Python has been shut down to avoid attempting to delete the objects (which are already dead)
		PyType.Release();
		PyPostInitFunction.Release();
		PropertyDefs.Reset();
	}

	// PyMetaData = FPyWrapperStructMetaData();
}

void UUPyGeneratedStruct::UnregisterGeneratedType()
{
	if (PyType)
	{
		FUPyWrapperTypeRegistry::Get().UnregisterWrappedStructType(this);
	}
}

#if WITH_EDITOR
void UUPyGeneratedStruct::DiscardForReload()
{
	const FString DiscardedName = MakeUniqueObjectName(GetOuter(), GetClass(), *FString::Printf(TEXT("%s_DISCARDED"), *GetName())).ToString();
	SetFlags(RF_NewerVersionExists);
	ClearFlags(RF_Public | RF_Standalone);
	Rename(*DiscardedName, nullptr, REN_DontCreateRedirectors);
	UnregisterGeneratedType();
	UPyGenUtil::ReleaseLegacyRedirector(StructRedirector, this);
}
#endif

UUPyGeneratedStruct* UUPyGeneratedStruct::GenerateStruct(PyTypeObject* InPyType, const FUPyUStructDefinitionOptions* InOptions)
{
	// Get the correct super struct from the parent type in Python
	const UScriptStruct* SuperStruct = nullptr;
	if (InPyType->tp_base != &UPyWrapperStructType)
	{
		SuperStruct = FUPyWrapperTypeRegistry::Get().FindStruct(InPyType->tp_base);
		if (!SuperStruct)
		{
			UPyUtil::SetPythonError(PyExc_Exception, InPyType, TEXT("No super struct could be found for this Python type"));
			return nullptr;
		}
	}

	FUPyTypeObjectPtr ReloadPreviousPyType;
#if WITH_EDITOR
	bool bCreatedByReload = false;
	bool bMatchByName = false;
	if (!UPyGenUtil::TakeReloadPreviousType(InPyType, bCreatedByReload, bMatchByName, ReloadPreviousPyType))
	{
		return nullptr;
	}
#endif

	// Builder used to generate the struct
	FUPythonGeneratedStructBuilder PythonStructBuilder((UScriptStruct*)SuperStruct, InPyType, InOptions, ReloadPreviousPyType.GetPtr());

#if WITH_EDITOR
	if (bMatchByName)
	{
		if (PyTypeObject* OldPyType = PythonStructBuilder.MatchOldStructByName())
		{
			ReloadPreviousPyType = FUPyTypeObjectPtr::NewReference(OldPyType);
		}
	}

	// A struct that a hot reload adds must not replace an existing struct
	if (bCreatedByReload && !ReloadPreviousPyType && !PythonStructBuilder.CanAddStructForReload())
	{
		return nullptr;
	}
#endif

	// Add the fields to this struct
	{
		PyObject* FieldKey = nullptr;
		PyObject* FieldValue = nullptr;
		Py_ssize_t FieldIndex = 0;
		while (PyDict_Next(InPyType->tp_dict, &FieldIndex, &FieldKey, &FieldValue))
		{
			const FString FieldName = UPyUtil::PyObjectToUEString(FieldKey);

			if (PyObject_IsInstance(FieldValue, (PyObject*)&UPyUValueDefType) == 1)
			{
				// Values are not supported on structs
				UPyUtil::SetPythonError(PyExc_Exception, InPyType, TEXT("Structs do not support values"));
				return nullptr;
			}

			if (PyObject_IsInstance(FieldValue, (PyObject*)&UPyFPropertyDefType) == 1)
			{
				FUPyFPropertyDef* PyPropDef = (FUPyFPropertyDef*)FieldValue;
				if (!PythonStructBuilder.CreatePropertyFromDefinition(FieldName, PyPropDef))
				{
					return nullptr;
				}
			}

			if (PyObject_IsInstance(FieldValue, (PyObject*)&UPyUFunctionDefType) == 1)
			{
				// Functions are not supported on structs
				UPyUtil::SetPythonError(PyExc_Exception, InPyType, TEXT("Structs do not support methods"));
				return nullptr;
			}
		}
	}

	FUPyObjectPtr PyPostInitFunction = FUPyObjectPtr::StealReference(UPyGenUtil::GetPostInitFunc(InPyType));
	if (PyErr_Occurred())
	{
		return nullptr;
	}

#if WITH_EDITOR
	// A hot reload keeps the struct it re-created, or rejects the change; it never regenerates a struct that is in use
	if (ReloadPreviousPyType)
	{
		return PythonStructBuilder.RetainOldStruct(PyPostInitFunction);
	}
#endif

	// Finalize the struct with its optional post-init function
	UUPyGeneratedStruct* GeneratedStruct = PythonStructBuilder.Finalize(MoveTemp(PyPostInitFunction));

#if WITH_EDITOR
	if (GeneratedStruct && bCreatedByReload)
	{
		FUPyWrapperTypeReinstancer::Get().AddReloadAddedType(GeneratedStruct);
	}
#endif

	return GeneratedStruct;
}

FUPyUStructDecorator* FUPyUStructDecorator::New(PyTypeObject* InType, PyObject* InArgs, PyObject* InKwds)
{
	FUPyUStructDecorator* Self = (FUPyUStructDecorator*)InType->tp_alloc(InType, 0);
	if (Self)
	{
		Self->Options.MetaData = nullptr;
		Self->Options.bHasBlueprintType = false;
		Self->Options.bBlueprintType = true;
		Self->Options.bHasNotBlueprintType = false;
		Self->Options.bNotBlueprintType = false;
	}
	return Self;
}

void FUPyUStructDecorator::Dealloc(FUPyUStructDecorator* InSelf)
{
	PyObject_GC_UnTrack(InSelf);
	Deinit(InSelf);
	Py_TYPE(InSelf)->tp_free((PyObject*)InSelf);
}

int FUPyUStructDecorator::Init(FUPyUStructDecorator* InSelf, PyObject* InArgs, PyObject* InKwds)
{
	Deinit(InSelf);

	PyObject* PyMetaObj = nullptr;
	PyObject* PyBlueprintTypeObj = nullptr;
	PyObject* PyNotBlueprintTypeObj = nullptr;

	static const char *ArgsKwdList[] = { "Meta", "BlueprintType", "NotBlueprintType", nullptr };
	if (!PyArg_ParseTupleAndKeywords(InArgs, InKwds, "|OOO:call", (char**)ArgsKwdList, &PyMetaObj, &PyBlueprintTypeObj, &PyNotBlueprintTypeObj))
	{
		return -1;
	}

	if (!PyMetaObj)
	{
		PyMetaObj = Py_None;
	}
	if (PyMetaObj != Py_None && !PyDict_Check(PyMetaObj))
	{
		UPyUtil::SetPythonError(PyExc_TypeError, InSelf, TEXT("Failed to convert parameter 'Meta' (expected 'None' or 'dict')"));
		return -1;
	}

	const FString ErrorCtxt = UPyUtil::GetErrorContext(InSelf);
	if (!ConvertStructOptionalBool(PyBlueprintTypeObj, InSelf->Options.bBlueprintType, InSelf->Options.bHasBlueprintType, *ErrorCtxt, TEXT("BlueprintType"))
		|| !ConvertStructOptionalBool(PyNotBlueprintTypeObj, InSelf->Options.bNotBlueprintType, InSelf->Options.bHasNotBlueprintType, *ErrorCtxt, TEXT("NotBlueprintType")))
	{
		return -1;
	}

	if (InSelf->Options.bHasBlueprintType && InSelf->Options.bBlueprintType && InSelf->Options.bHasNotBlueprintType && InSelf->Options.bNotBlueprintType)
	{
		UPyUtil::SetPythonError(PyExc_ValueError, *ErrorCtxt, TEXT("Parameters 'BlueprintType=True' and 'NotBlueprintType=True' cannot be combined"));
		return -1;
	}

	Py_INCREF(PyMetaObj);
	InSelf->Options.MetaData = PyMetaObj;

	return 0;
}

void FUPyUStructDecorator::Deinit(FUPyUStructDecorator* InSelf)
{
	GCClear(InSelf);
	InSelf->Options.bHasBlueprintType = false;
	InSelf->Options.bBlueprintType = true;
	InSelf->Options.bHasNotBlueprintType = false;
	InSelf->Options.bNotBlueprintType = false;
}

int FUPyUStructDecorator::GCTraverse(FUPyUStructDecorator* InSelf, visitproc InVisit, void* InArg)
{
	visitproc visit = InVisit;
	void* arg = InArg;

	Py_VISIT(InSelf->Options.MetaData);
	return 0;
}

int FUPyUStructDecorator::GCClear(FUPyUStructDecorator* InSelf)
{
	Py_CLEAR(InSelf->Options.MetaData);
	return 0;
}

PyObject* FUPyUStructDecorator::Call(FUPyUStructDecorator* InSelf, PyObject* InArgs, PyObject* InKwds)
{
	return PyCallGenerateStruct((PyObject*)InSelf, InArgs, nullptr);
}
