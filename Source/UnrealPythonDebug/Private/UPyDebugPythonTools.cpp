#include "UPyDebugPythonTools.h"

#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)

// Engine headers must precede UnrealPython headers that include Python.h.
#include "UnrealPythonDebug.h"
#include "UPyDebugEngineTools.h"
#include "Dom/JsonObject.h"
#include "Dom/JsonValue.h"
#include "Engine/World.h"
#include "HAL/FileManager.h"
#include "Interfaces/IPluginManager.h"
#include "Misc/Paths.h"
#include "ProfilingDebugging/CpuProfilerTrace.h"
#include "Serialization/JsonReader.h"
#include "Serialization/JsonSerializer.h"
#include "Serialization/JsonWriter.h"

// UnrealPython headers (include Python.h) go last.
#include "UPyCommon.h"
#include "UPyManager.h"
#include "Core/UPyConversion.h"
#include "Core/UPyGIL.h"
#include "Core/UPyPtr.h"
#include "PyGameFramework/UPyGameInstance.h"

namespace UPyDebugPythonInternal
{
	const char* AgentModuleName = "ue_debug_agent";

	bool bAgentBootstrapped = false;
	bool bNeedsFrameTick = false;
	bool bHasSoftBreakpoints = false;

	PyObject* PyInsightsBegin(PyObject* /*Self*/, PyObject* Args)
	{
		const char* EventName = nullptr;
		const char* FileName = nullptr;
		unsigned int LineNumber = 0;
		if (!PyArg_ParseTuple(Args, "s|sI", &EventName, &FileName, &LineNumber))
		{
			return nullptr;
		}
#if CPUPROFILERTRACE_ENABLED
		if (EventName && EventName[0] != '\0')
		{
			FCpuProfilerTrace::OutputBeginDynamicEvent(EventName, FileName, LineNumber);
		}
#endif
		Py_RETURN_NONE;
	}

	PyObject* PyInsightsEnd(PyObject* /*Self*/, PyObject* /*Args*/)
	{
#if CPUPROFILERTRACE_ENABLED
		FCpuProfilerTrace::OutputEndEvent();
#endif
		Py_RETURN_NONE;
	}

	PyMethodDef InsightsBeginDef = {
		"_cpp_insights_begin",
		PyInsightsBegin,
		METH_VARARGS,
		"Begin an Unreal Insights dynamic CPU profiler scope from Python."
	};

	PyMethodDef InsightsEndDef = {
		"_cpp_insights_end",
		PyInsightsEnd,
		METH_NOARGS,
		"End an Unreal Insights dynamic CPU profiler scope from Python."
	};

	void BindInsightsCallbacks(PyObject* AgentMod)
	{
		if (!AgentMod)
		{
			return;
		}
		if (PyObject* BeginFn = PyCFunction_New(&InsightsBeginDef, nullptr))
		{
			PyObject_SetAttrString(AgentMod, "_cpp_insights_begin", BeginFn);
			Py_DECREF(BeginFn);
		}
		if (PyObject* EndFn = PyCFunction_New(&InsightsEndDef, nullptr))
		{
			PyObject_SetAttrString(AgentMod, "_cpp_insights_end", EndFn);
			Py_DECREF(EndFn);
		}
		PyErr_Clear();
	}

	FString SerializeJsonObject(const TSharedRef<FJsonObject>& Obj)
	{
		FString Output;
		TSharedRef<TJsonWriter<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>> Writer =
			TJsonWriterFactory<TCHAR, TCondensedJsonPrintPolicy<TCHAR>>::Create(&Output);
		FJsonSerializer::Serialize(Obj, Writer);
		return Output;
	}

	FString FetchAndClearPythonError()
	{
		if (!PyErr_Occurred())
		{
			return TEXT("Unknown Python error.");
		}

		PyObject* Type = nullptr;
		PyObject* Value = nullptr;
		PyObject* Traceback = nullptr;
		PyErr_Fetch(&Type, &Value, &Traceback);
		PyErr_NormalizeException(&Type, &Value, &Traceback);

		FString Formatted;
		FUPyObjectPtr TbMod = FUPyObjectPtr::StealReference(PyImport_ImportModule("traceback"));
		if (TbMod)
		{
			FUPyObjectPtr Lines = FUPyObjectPtr::StealReference(PyObject_CallMethod(
				TbMod,
				"format_exception",
				"OOO",
				Type ? Type : Py_None,
				Value ? Value : Py_None,
				Traceback ? Traceback : Py_None));
			if (Lines)
			{
				FUPyObjectPtr Empty = FUPyObjectPtr::StealReference(PyUnicode_FromString(""));
				FUPyObjectPtr Joined = Empty ? FUPyObjectPtr::StealReference(PyUnicode_Join(Empty, Lines)) : FUPyObjectPtr();
				if (Joined)
				{
					UPyConversion::Nativize(Joined, Formatted);
				}
			}
		}

		if (Formatted.IsEmpty() && Value)
		{
			FUPyObjectPtr StrVal = FUPyObjectPtr::StealReference(PyObject_Str(Value));
			if (StrVal)
			{
				UPyConversion::Nativize(StrVal, Formatted);
			}
		}

		Py_XDECREF(Type);
		Py_XDECREF(Value);
		Py_XDECREF(Traceback);
		PyErr_Clear();
		return Formatted.IsEmpty() ? TEXT("Python exception occurred.") : Formatted;
	}

	void EnsurePluginPythonPathOnSysPath()
	{
		TSharedPtr<IPlugin> Plugin = IPluginManager::Get().FindPlugin(TEXT("UnrealPython"));
		if (!Plugin.IsValid())
		{
			return;
		}
		const FString RawPluginPythonPath = FPaths::Combine(Plugin->GetContentDir(), TEXT("Python"));
		const FString FullPluginPythonPath = FPaths::ConvertRelativePathToFull(RawPluginPythonPath);
		const FString ExternalPluginPythonPath = IFileManager::Get().ConvertToAbsolutePathForExternalAppForRead(*RawPluginPythonPath);

		PyObject* SysPath = PySys_GetObject("path"); // Borrowed reference.
		if (!SysPath || !PyList_Check(SysPath))
		{
			return;
		}

		auto AppendIfExists = [SysPath](const FString& CandidateDir)
		{
			if (CandidateDir.IsEmpty() || !FPaths::DirectoryExists(CandidateDir))
			{
				return;
			}
			PyObject* PyDir = nullptr;
			if (!UPyConversion::Pythonize(CandidateDir, PyDir) || !PyDir)
			{
				PyErr_Clear();
				return;
			}
			FUPyObjectPtr PyDirGuard = FUPyObjectPtr::StealReference(PyDir);
			const int Contains = PySequence_Contains(SysPath, PyDirGuard);
			if (Contains == 0)
			{
				PyList_Append(SysPath, PyDirGuard);
			}
			else if (Contains < 0)
			{
				PyErr_Clear();
			}
		};

		AppendIfExists(FullPluginPythonPath);
		if (!FPaths::IsSamePath(FullPluginPythonPath, ExternalPluginPythonPath))
		{
			AppendIfExists(ExternalPluginPythonPath);
		}
	}

	FUPyObjectPtr ImportAgentModule(FString& OutError)
	{
		EnsurePluginPythonPathOnSysPath();
		FUPyObjectPtr AgentMod = FUPyObjectPtr::StealReference(PyImport_ImportModule(AgentModuleName));
		if (!AgentMod)
		{
			OutError = FetchAndClearPythonError();
		}
		return AgentMod;
	}

	FUPyDebugRpcResponse ParseAgentJsonEnvelope(const FString& RawJson)
	{
		FUPyDebugRpcResponse Resp;
		TSharedPtr<FJsonObject> Envelope;
		TSharedRef<TJsonReader<>> Reader = TJsonReaderFactory<>::Create(RawJson);
		if (!FJsonSerializer::Deserialize(Reader, Envelope) || !Envelope.IsValid())
		{
			Resp.bSuccess = false;
			Resp.ErrorCode = -32020;
			Resp.ErrorMessage = TEXT("ue_debug_agent returned invalid JSON.");
			return Resp;
		}

		bool bOk = false;
		Envelope->TryGetBoolField(TEXT("ok"), bOk);

		const TSharedPtr<FJsonObject>* MetaObj = nullptr;
		if (Envelope->TryGetObjectField(TEXT("_meta"), MetaObj) && MetaObj && MetaObj->IsValid())
		{
			(*MetaObj)->TryGetBoolField(TEXT("needs_frame_tick"), bNeedsFrameTick);
			(*MetaObj)->TryGetBoolField(TEXT("has_soft_breakpoints"), bHasSoftBreakpoints);
		}

		if (bOk)
		{
			Resp.bSuccess = true;
			const TSharedPtr<FJsonObject>* ResultObj = nullptr;
			if (Envelope->TryGetObjectField(TEXT("result"), ResultObj) && ResultObj && ResultObj->IsValid())
			{
				Resp.Result = *ResultObj;
			}
			else
			{
				Resp.Result = MakeShared<FJsonObject>();
			}
		}
		else
		{
			Resp.bSuccess = false;
			int32 Code = -32021;
			Envelope->TryGetNumberField(TEXT("error_code"), Code);
			Resp.ErrorCode = Code;
			Envelope->TryGetStringField(TEXT("error"), Resp.ErrorMessage);
			Envelope->TryGetStringField(TEXT("hint"), Resp.ErrorHint);
			if (Resp.ErrorMessage.IsEmpty())
			{
				Resp.ErrorMessage = TEXT("Python debug agent reported an error.");
			}
		}

		return Resp;
	}
}

bool FUPyDebugPythonTools::EnsureAgentInstalled()
{
	if (UPyDebugPythonInternal::bAgentBootstrapped)
	{
		return true;
	}
	if (!Py_IsInitialized())
	{
		return false;
	}

	FUPyScopedGIL GIL;
	FString ImportErr;
	FUPyObjectPtr AgentMod = UPyDebugPythonInternal::ImportAgentModule(ImportErr);
	if (!AgentMod)
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("Failed to import ue_debug_agent: %s"), *ImportErr);
		return false;
	}

	UPyDebugPythonInternal::BindInsightsCallbacks(AgentMod);

	FUPyObjectPtr Ret = FUPyObjectPtr::StealReference(PyObject_CallMethod(AgentMod, "install_hooks", nullptr));
	if (!Ret)
	{
		UE_LOG(LogUnrealPythonDebug, Error, TEXT("ue_debug_agent.install_hooks failed: %s"), *UPyDebugPythonInternal::FetchAndClearPythonError());
		return false;
	}

	UPyDebugPythonInternal::bAgentBootstrapped = true;
	return true;
}

void FUPyDebugPythonTools::OnFrameTick(float DeltaTime)
{
	if (!UPyDebugPythonInternal::bNeedsFrameTick || !Py_IsInitialized())
	{
		return;
	}

	TRACE_CPUPROFILER_EVENT_SCOPE(UPyDebugPythonTools_OnFrameTick);

	FUPyScopedGIL GIL;
	FString ImportErr;
	FUPyObjectPtr AgentMod = UPyDebugPythonInternal::ImportAgentModule(ImportErr);
	if (!AgentMod)
	{
		return;
	}

	FUPyObjectPtr Ret = FUPyObjectPtr::StealReference(
		PyObject_CallMethod(AgentMod, "on_frame_tick", "dK", static_cast<double>(DeltaTime), static_cast<unsigned long long>(GFrameCounter)));
	if (!Ret)
	{
		UE_LOG(LogUnrealPythonDebug, Warning, TEXT("ue_debug_agent.on_frame_tick failed: %s"), *UPyDebugPythonInternal::FetchAndClearPythonError());
		return;
	}

	if (PyBool_Check(Ret) && Ret.GetPtr() == Py_False)
	{
		UPyDebugPythonInternal::bNeedsFrameTick = false;
	}
}

bool FUPyDebugPythonTools::ConsumePendingPauseRequest()
{
	if (!UPyDebugPythonInternal::bHasSoftBreakpoints || !Py_IsInitialized())
	{
		return false;
	}

	FUPyScopedGIL GIL;
	FString ImportErr;
	FUPyObjectPtr AgentMod = UPyDebugPythonInternal::ImportAgentModule(ImportErr);
	if (!AgentMod)
	{
		return false;
	}

	FUPyObjectPtr Ret = FUPyObjectPtr::StealReference(PyObject_CallMethod(AgentMod, "consume_pause_request", nullptr));
	if (!Ret)
	{
		PyErr_Clear();
		return false;
	}
	return PyObject_IsTrue(Ret) == 1;
}

FUPyDebugRpcResponse FUPyDebugPythonTools::HandleInspectMemory(const TSharedPtr<FJsonObject>& Params)
{
	FUPyDebugRpcResponse Resp;
	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();

	TArray<UObject*> OwnedObjects;
	UUPyManager::Get()->GetPythonOwnedObjectsSnapshot(OwnedObjects);

	TMap<FString, int32> ClassHistogram;
	for (UObject* Obj : OwnedObjects)
	{
		if (!IsValid(Obj))
		{
			continue;
		}
		ClassHistogram.FindOrAdd(Obj->GetClass()->GetName()) += 1;
	}

	ClassHistogram.ValueSort([](int32 A, int32 B) { return A > B; });

	int32 SampleLimit = 50;
	Params->TryGetNumberField(TEXT("sample_limit"), SampleLimit);
	SampleLimit = FMath::Clamp(SampleLimit, 1, 200);

	TSharedRef<FJsonObject> HistObj = MakeShared<FJsonObject>();
	for (const TPair<FString, int32>& Pair : ClassHistogram)
	{
		HistObj->SetNumberField(Pair.Key, Pair.Value);
	}

	TArray<TSharedPtr<FJsonValue>> SamplesJson;
	const int32 NumSamples = FMath::Min(SampleLimit, OwnedObjects.Num());
	for (int32 i = 0; i < NumSamples; ++i)
	{
		UObject* Obj = OwnedObjects[i];
		if (!IsValid(Obj))
		{
			continue;
		}
		TSharedRef<FJsonObject> Sample = MakeShared<FJsonObject>();
		Sample->SetStringField(TEXT("name"), Obj->GetName());
		Sample->SetStringField(TEXT("class"), Obj->GetClass()->GetName());
		Sample->SetStringField(TEXT("path"), Obj->GetPathName());
		SamplesJson.Add(MakeShared<FJsonValueObject>(Sample));
	}

	Out->SetNumberField(TEXT("python_owned_uobject_count"), OwnedObjects.Num());
	Out->SetObjectField(TEXT("python_owned_by_class"), HistObj);
	Out->SetArrayField(TEXT("python_owned_samples"), SamplesJson);

	if (Py_IsInitialized())
	{
		FUPyDebugRpcResponse PyStatsResp = HandlePythonRpc(TEXT("python.memory_stats"), Params);
		if (PyStatsResp.bSuccess && PyStatsResp.Result.IsValid())
		{
			Out->SetObjectField(TEXT("python_vm"), PyStatsResp.Result.ToSharedRef());
		}
	}

	Resp.bSuccess = true;
	Resp.Result = Out;
	return Resp;
}

FUPyDebugRpcResponse FUPyDebugPythonTools::HandlePythonRpc(const FString& Method, const TSharedPtr<FJsonObject>& Params)
{
	TRACE_CPUPROFILER_EVENT_SCOPE(UPyDebugPythonTools_HandlePythonRpc);
	if (!Py_IsInitialized())
	{
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32022;
		Err.ErrorMessage = TEXT("UnrealPython VM is not initialized.");
		Err.ErrorHint = TEXT("Verify UnrealPython plugin initialized cleanly and UE built-in Python is disabled (-DisablePython).");
		return Err;
	}

	EnsureAgentInstalled();

	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* TargetWorld = FUPyDebugEngineTools::ResolveWorld(WorldId, &ResolvedWorldId);

	const FString ParamsJson = UPyDebugPythonInternal::SerializeJsonObject(Params.IsValid() ? Params.ToSharedRef() : MakeShared<FJsonObject>());

	FUPyScopedGIL GIL;
	FString ImportErr;
	FUPyObjectPtr AgentMod = UPyDebugPythonInternal::ImportAgentModule(ImportErr);
	if (!AgentMod)
	{
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32023;
		Err.ErrorMessage = FString::Printf(TEXT("Failed to import ue_debug_agent: %s"), *ImportErr);
		return Err;
	}

	FUPyObjectPtr ContextDict = FUPyObjectPtr::StealReference(PyDict_New());
	if (!ContextDict)
	{
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32024;
		Err.ErrorMessage = TEXT("Failed to allocate Python context dict.");
		return Err;
	}

	auto SetContextStr = [&ContextDict](const char* Key, const FString& Val)
	{
		PyObject* PyVal = nullptr;
		if (UPyConversion::Pythonize(Val, PyVal) && PyVal)
		{
			PyDict_SetItemString(ContextDict, Key, PyVal);
			Py_DECREF(PyVal);
		}
		else
		{
			PyErr_Clear();
		}
	};

	SetContextStr("world_id", ResolvedWorldId);
	FUPyObjectPtr PyFrame = FUPyObjectPtr::StealReference(PyLong_FromUnsignedLongLong(static_cast<unsigned long long>(GFrameCounter)));
	if (PyFrame)
	{
		PyDict_SetItemString(ContextDict, "frame", PyFrame);
	}

	if (TargetWorld)
	{
		if (PyObject* PyWorld = UPyConversion::PythonizeObject(TargetWorld))
		{
			PyDict_SetItemString(ContextDict, "world", PyWorld);
			Py_DECREF(PyWorld);
		}
		else
		{
			PyErr_Clear();
		}

		if (UGameInstance* GI = TargetWorld->GetGameInstance())
		{
			if (PyObject* PyGI = UPyConversion::PythonizeObject(GI))
			{
				PyDict_SetItemString(ContextDict, "game_instance", PyGI);
				Py_DECREF(PyGI);
			}
			else
			{
				PyErr_Clear();
			}

			if (UUPyGameInstance* UPyGI = Cast<UUPyGameInstance>(GI))
			{
				SetContextStr("py_game_instance_module", UPyGI->GetGameInstanceModuleName());
				if (PyObject* PyGIObj = UPyGI->GetGameInstancePythonObject())
				{
					PyDict_SetItemString(ContextDict, "py_game_instance", PyGIObj);
				}
			}
		}
	}

	PyObject* PyMethod = nullptr;
	PyObject* PyParamsJson = nullptr;
	if (!UPyConversion::Pythonize(Method, PyMethod) || !UPyConversion::Pythonize(ParamsJson, PyParamsJson))
	{
		Py_XDECREF(PyMethod);
		Py_XDECREF(PyParamsJson);
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32025;
		Err.ErrorMessage = UPyDebugPythonInternal::FetchAndClearPythonError();
		return Err;
	}
	FUPyObjectPtr MethodGuard = FUPyObjectPtr::StealReference(PyMethod);
	FUPyObjectPtr ParamsGuard = FUPyObjectPtr::StealReference(PyParamsJson);

	FUPyObjectPtr HandleRpcFn = FUPyObjectPtr::StealReference(PyObject_GetAttrString(AgentMod, "handle_rpc"));
	if (!HandleRpcFn || !PyCallable_Check(HandleRpcFn))
	{
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32026;
		Err.ErrorMessage = TEXT("ue_debug_agent.handle_rpc is missing or not callable.");
		return Err;
	}

	FUPyObjectPtr RawResult = FUPyObjectPtr::StealReference(
		PyObject_CallFunctionObjArgs(HandleRpcFn, MethodGuard.GetPtr(), ParamsGuard.GetPtr(), ContextDict.GetPtr(), nullptr));
	if (!RawResult)
	{
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32027;
		Err.ErrorMessage = UPyDebugPythonInternal::FetchAndClearPythonError();
		return Err;
	}

	FString ResultJson;
	if (!UPyConversion::Nativize(RawResult, ResultJson))
	{
		FUPyDebugRpcResponse Err;
		Err.bSuccess = false;
		Err.ErrorCode = -32028;
		Err.ErrorMessage = UPyDebugPythonInternal::FetchAndClearPythonError();
		return Err;
	}

	return UPyDebugPythonInternal::ParseAgentJsonEnvelope(ResultJson);
}

#endif // !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
