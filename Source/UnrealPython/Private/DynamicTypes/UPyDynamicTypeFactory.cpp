
#include "DynamicTypes/UPyDynamicTypeFactory.h"
#include "DynamicTypes/UPyGeneratedWrappedClassType.h"
#include "DynamicTypes/UPyGeneratedWrappedStructType.h"
#include "Wrapper/UPyWrapperObjectBase.h"
#include "Wrapper/UPyWrapperStruct.h"

void FUPyDynamicTypeFactory::GenerateWrappedPropertyForClass(const UClass* InClass, FUPyGeneratedWrappedClassType* GeneratedWrappedType, const FProperty* InProp)
{
	if (!UPyGenUtil::ShouldExportProperty(InProp))
	{
		return;
	}

	UPyGenUtil::FGeneratedWrappedGetSet& Property = GeneratedWrappedType->GetSets.TypeGetSets.AddDefaulted_GetRef();
	Property.GetSetName = UPyGenUtil::TCHARToUTF8Buffer(*InProp->GetName());
	Property.Prop.SetProperty(InProp);
	Property.GetCallback = (getter)&FUPyWrapperObjectBase::Getter_Impl;
	Property.SetCallback = (setter)&FUPyWrapperObjectBase::Setter_Impl;
}

void FUPyDynamicTypeFactory::GenerateWrappedMethodForClass(const UClass* InClass, FUPyGeneratedWrappedClassType* GeneratedWrappedType, const UFunction* InFunc)
{
	UPyGenUtil::FGeneratedWrappedMethod& Method = GeneratedWrappedType->Methods.TypeMethods.AddDefaulted_GetRef();
	Method.MethodName = UPyGenUtil::TCHARToUTF8Buffer(*InFunc->GetName());
	Method.MethodFunc.SetFunction(InFunc);

	const bool bHasArgs = !Method.MethodFunc.InputParams.IsEmpty();
	Method.MethodFlags = bHasArgs ? METH_VARARGS | METH_KEYWORDS : METH_NOARGS;
	if (InFunc->HasAnyFunctionFlags(FUNC_Static))
	{
		Method.MethodFlags |= METH_CLASS;
		Method.MethodCallback = bHasArgs ? UPyCFunctionWithClosureCast(&FUPyWrapperObjectBase::CallClassMethodWithArgs_Impl) : UPyCFunctionWithClosureCast(&FUPyWrapperObjectBase::CallClassMethodNoArgs_Impl);
	}
	else
	{
		Method.MethodCallback = bHasArgs ? UPyCFunctionWithClosureCast(&FUPyWrapperObjectBase::CallMethodWithArgs_Impl) : UPyCFunctionWithClosureCast(&FUPyWrapperObjectBase::CallMethodNoArgs_Impl);
	}
}

void FUPyDynamicTypeFactory::GenerateWrappedConstantForClass(FUPyGeneratedWrappedClassType* GeneratedWrappedType, const UFunction* InFunc)
{
	// Only static functions can be constants
	if (!InFunc->HasAnyFunctionFlags(FUNC_Static))
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Non-static function '%s.%s' is marked as 'ScriptConstant' but only static functions can be hoisted."), *InFunc->GetOwnerClass()->GetPathName(), *InFunc->GetName());
		return;
	}

	// Verify that the function signature is valid
	UPyGenUtil::FGeneratedWrappedFunction ConstantFunc;
	ConstantFunc.SetFunction(InFunc);
	if (ConstantFunc.InputParams.Num() != 0 || ConstantFunc.OutputParams.Num() != 1)
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Function '%s.%s' is marked as 'ScriptConstant' but has an invalid signature (it must return a value and take no arguments)."), *InFunc->GetOwnerClass()->GetPathName(), *InFunc->GetName());
		return;
	}

	UPyGenUtil::FGeneratedWrappedConstant& Constant = GeneratedWrappedType->Constants.TypeConstants.AddDefaulted_GetRef();
	Constant.ConstantName = UPyGenUtil::TCHARToUTF8Buffer(*UPyGenUtil::GetScriptConstantPythonName(InFunc));
	Constant.ConstantFunc = MoveTemp(ConstantFunc);
}

void FUPyDynamicTypeFactory::GenerateWrappedPropertyForStruct(const UScriptStruct* InStruct,
	FUPyGeneratedWrappedStructType* GeneratedWrappedType, const FProperty* InProp)
{
	UPyGenUtil::FGeneratedWrappedGetSet& Property = GeneratedWrappedType->GetSets.TypeGetSets.AddDefaulted_GetRef();
	Property.GetSetName = UPyGenUtil::TCHARToUTF8Buffer(*InProp->GetName());
	Property.Prop.SetProperty(InProp);
	Property.GetCallback = (getter)&FUPyWrapperStruct::Getter_Impl;
	Property.SetCallback = (setter)&FUPyWrapperStruct::Setter_Impl;
}
