
#include "UPyCodeGenerator.h"
#include "ProfilingDebugging/ScopedTimers.h"
#include "Core/UPyGIL.h"
#include "Utils/UPyGenUtil.h"
#include "Utils/UPyUtil.h"
#include "UObject/UnrealType.h"
#include "UPyCommon.h"
#include "DynamicTypes/UPyGeneratedWrappedType.h"
#include "Algo/Sort.h"
#include "Dom/JsonObject.h"
#include "Dom/JsonValue.h"
#include "HAL/FileManager.h"
#include "Interfaces/IPluginManager.h"
#include "Misc/FileHelper.h"
#include "Misc/Paths.h"
#include "Policies/PrettyJsonPrintPolicy.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"
#include "Wrapper/UPyWrapperTypeRegistry.h"

#define LOCTEXT_NAMESPACE "UPyCodeGenerator"

FUPyCodeGenerator& FUPyCodeGenerator::Get()
{
	static FUPyCodeGenerator Instance;
	return Instance;
}

FUPyCodeGenerator::FUPyCodeGenerator()
{
}

void FUPyCodeGenerator::GenerateAllCode()
{
	double GenerateDuration = 0.0;
	{
		FScopedDurationTimer GenerateDurationTimer(GenerateDuration);

		SaveJsonToFile();
	}

	UE_LOG(LogUnrealPython, Verbose, TEXT("Native Python metadata export took %f seconds."), GenerateDuration);
}

void FUPyCodeGenerator::SaveJsonToFile() const
{
	const TSharedPtr<IPlugin> Plugin = IPluginManager::Get().FindPlugin(TEXT("UnrealPython"));
	if (!Plugin || !Py_IsInitialized())
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Cannot export native metadata without an initialized UnrealPython plugin."));
		return;
	}

	TSharedRef<FJsonObject> RootJson = MakeShared<FJsonObject>();
	TArray<FNativeModuleJsonInfo> NativeModulesJson;

	auto AppendMethods = [](TArray<FNativeModuleMethodJsonInfo>& Out, const PyMethodDef* Methods)
	{
		for (const PyMethodDef* Method = Methods; Method && Method->ml_name; ++Method)
		{
			FNativeModuleMethodJsonInfo& Info = Out.AddDefaulted_GetRef();
			Info.MethodName = UTF8_TO_TCHAR(Method->ml_name);
			Info.PyMethodFlags = Method->ml_flags;
			if (Method->ml_doc)
			{
				Info.MethodDoc = UTF8_TO_TCHAR(Method->ml_doc);
			}
		}
	};

	{
		FUPyScopedGIL GIL;
		NativeModulesJson.AddDefaulted_GetRef().ModuleName = TEXT("ue");
		for (const UPyGenUtil::FNativePythonModule& NativeModule : FUPyWrapperTypeRegistry::Get().GetNativePythonModules())
		{
			AppendMethods(NativeModulesJson[0].NativeMethods, NativeModule.PyModuleMethods);
			for (const PyTypeObject* Type : NativeModule.PyModuleTypes)
			{
				if (Type && Type->tp_name)
				{
					FNativeModuleJsonInfo& ModuleInfo = NativeModulesJson.AddDefaulted_GetRef();
					ModuleInfo.ModuleName = UTF8_TO_TCHAR(Type->tp_name);
					AppendMethods(ModuleInfo.NativeMethods, Type->tp_methods);
				}
			}
		}
	}

	for (const FNativeModuleJsonInfo& ModuleJsonInfo : NativeModulesJson)
	{
		TSharedPtr<FJsonObject> ModuleJsonObject = MakeShared<FJsonObject>();

		TArray<TSharedPtr<FJsonValue>> NativeMethodsArray;
		for (const FNativeModuleMethodJsonInfo& MethodInfo : ModuleJsonInfo.NativeMethods)
		{
			TSharedPtr<FJsonObject> MethodObject = MakeShared<FJsonObject>();
			MethodObject->SetStringField(TEXT("MethodName"), MethodInfo.MethodName);
			MethodObject->SetStringField(TEXT("MethodDoc"), MethodInfo.MethodDoc);
			MethodObject->SetNumberField(TEXT("PyMethodFlags"), MethodInfo.PyMethodFlags);
			NativeMethodsArray.Add(MakeShared<FJsonValueObject>(MethodObject));
		}
		ModuleJsonObject->SetArrayField(TEXT("NativeMethods"), NativeMethodsArray);

		RootJson->SetObjectField(ModuleJsonInfo.ModuleName, ModuleJsonObject);
	}

	FString OutputString;
	TSharedRef<TJsonWriter<TCHAR, TPrettyJsonPrintPolicy<TCHAR>>> JsonWriter = TJsonWriterFactory<TCHAR, TPrettyJsonPrintPolicy<TCHAR>>::Create(&OutputString);
	const bool bSerialised = FJsonSerializer::Serialize(RootJson, JsonWriter);

	if (bSerialised)
	{
		const FString OutputDir = FPaths::Combine(Plugin->GetBaseDir(), TEXT("Tools"), TEXT("ReflectionData"));
		IFileManager::Get().MakeDirectory(*OutputDir, true);

		const FString OutputPath = FPaths::Combine(OutputDir, TEXT("native_module.json"));
		if (FFileHelper::SaveStringToFile(OutputString, *OutputPath))
		{
			UE_LOG(LogUnrealPython, Log, TEXT("Saved generated Python metadata to: %s"), *OutputPath);
		}
		else
		{
			UE_LOG(LogUnrealPython, Error, TEXT("Failed to write generated Python metadata to: %s"), *OutputPath);
		}
	}
	else
	{
		UE_LOG(LogUnrealPython, Error, TEXT("Failed to serialise generated Python metadata to JSON."));
	}
}

#undef LOCTEXT_NAMESPACE
