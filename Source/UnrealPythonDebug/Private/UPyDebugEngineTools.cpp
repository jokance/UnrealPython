#include "UPyDebugEngineTools.h"

#if !UE_BUILD_SHIPPING

// Engine headers must come before UnrealPython headers that include Python.h.
#include "UnrealPythonDebug.h"
#include "UPyDebugLogCapture.h"
#include "Blueprint/UserWidget.h"
#include "Blueprint/WidgetTree.h"
#include "Components/Button.h"
#include "Components/EditableTextBox.h"
#include "Components/RichTextBlock.h"
#include "Components/SceneComponent.h"
#include "Components/TextBlock.h"
#include "Components/Widget.h"
#include "Dom/JsonObject.h"
#include "Dom/JsonValue.h"
#include "Engine/Engine.h"
#include "Engine/GameViewportClient.h"
#include "Engine/World.h"
#include "EngineUtils.h"
#include "Framework/Application/SlateApplication.h"
#include "Widgets/SViewport.h"
#include "GameFramework/Actor.h"
#include "GameFramework/PlayerController.h"
#include "GameFramework/PlayerInput.h"
#include "HAL/FileManager.h"
#include "HAL/IConsoleManager.h"
#include "HAL/PlatformProcess.h"
#include "HAL/PlatformTime.h"
#include "IImageWrapper.h"
#include "IImageWrapperModule.h"
#include "Input/Events.h"
#include "InputCoreTypes.h"
#include "Kismet/GameplayStatics.h"
#include "Misc/App.h"
#include "Misc/Base64.h"
#include "Misc/DateTime.h"
#include "Misc/FileHelper.h"
#include "Misc/OutputDeviceRedirector.h"
#include "Misc/Paths.h"
#include "Modules/ModuleManager.h"
#include "UnrealClient.h"
#include "UObject/UnrealType.h"
#include "UObject/UObjectIterator.h"

#if WITH_EDITOR
#include "Editor.h"
#endif

// UnrealPython headers (include Python.h) go last.
#include "UPyManager.h"
#include "PyGameFramework/UPyGameInstance.h"

namespace UPyDebugEngineInternal
{
	FString WorldTypeToString(EWorldType::Type WorldType)
	{
		switch (WorldType)
		{
		case EWorldType::Game:          return TEXT("Game");
		case EWorldType::Editor:        return TEXT("Editor");
		case EWorldType::PIE:           return TEXT("PIE");
		case EWorldType::EditorPreview: return TEXT("EditorPreview");
		case EWorldType::GamePreview:   return TEXT("GamePreview");
		case EWorldType::GameRPC:       return TEXT("GameRPC");
		case EWorldType::Inactive:      return TEXT("Inactive");
		default:                        return TEXT("None");
		}
	}

	FString NetModeToString(ENetMode NetMode)
	{
		switch (NetMode)
		{
		case NM_Standalone:      return TEXT("Standalone");
		case NM_DedicatedServer: return TEXT("DedicatedServer");
		case NM_ListenServer:    return TEXT("ListenServer");
		case NM_Client:          return TEXT("Client");
		default:                 return TEXT("Unknown");
		}
	}

	FString VisibilityToString(ESlateVisibility Vis)
	{
		switch (Vis)
		{
		case ESlateVisibility::Visible:              return TEXT("Visible");
		case ESlateVisibility::Collapsed:            return TEXT("Collapsed");
		case ESlateVisibility::Hidden:               return TEXT("Hidden");
		case ESlateVisibility::HitTestInvisible:     return TEXT("HitTestInvisible");
		case ESlateVisibility::SelfHitTestInvisible: return TEXT("SelfHitTestInvisible");
		default:                                     return TEXT("Unknown");
		}
	}

	TSharedRef<FJsonObject> MakeVectorJson(const FVector& V)
	{
		TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetNumberField(TEXT("x"), V.X);
		Obj->SetNumberField(TEXT("y"), V.Y);
		Obj->SetNumberField(TEXT("z"), V.Z);
		return Obj;
	}

	TSharedRef<FJsonObject> MakeRotatorJson(const FRotator& R)
	{
		TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetNumberField(TEXT("pitch"), R.Pitch);
		Obj->SetNumberField(TEXT("yaw"), R.Yaw);
		Obj->SetNumberField(TEXT("roll"), R.Roll);
		return Obj;
	}

	FUPyDebugRpcResponse MakeSuccess(const TSharedRef<FJsonObject>& Data)
	{
		FUPyDebugRpcResponse Resp;
		Resp.bSuccess = true;
		Resp.Result = Data;
		return Resp;
	}

	FUPyDebugRpcResponse MakeError(int32 Code, const FString& Message, const FString& Hint = FString())
	{
		FUPyDebugRpcResponse Resp;
		Resp.bSuccess = false;
		Resp.ErrorCode = Code;
		Resp.ErrorMessage = Message;
		Resp.ErrorHint = Hint;
		return Resp;
	}

	FString TruncateString(const FString& InStr, int32 MaxLen)
	{
		if (MaxLen <= 0 || InStr.Len() <= MaxLen)
		{
			return InStr;
		}
		return InStr.Left(MaxLen) + TEXT("...[truncated]");
	}

	TSharedRef<FJsonObject> BuildWidgetJson(UWidget* Widget, int32 Depth, int32 MaxDepth, int32& InOutCount, int32 MaxWidgets, int32 MaxStrLen)
	{
		TSharedRef<FJsonObject> Obj = MakeShared<FJsonObject>();
		Obj->SetStringField(TEXT("name"), Widget->GetName());
		Obj->SetStringField(TEXT("path"), Widget->GetPathName());
		Obj->SetStringField(TEXT("class"), Widget->GetClass()->GetName());
		Obj->SetStringField(TEXT("visibility"), VisibilityToString(Widget->GetVisibility()));
		Obj->SetBoolField(TEXT("is_visible"), Widget->IsVisible());
		Obj->SetBoolField(TEXT("is_enabled"), Widget->GetIsEnabled());
		Obj->SetBoolField(TEXT("is_hovered"), Widget->IsHovered());
		Obj->SetBoolField(TEXT("has_keyboard_focus"), Widget->HasKeyboardFocus());

		if (const UUserWidget* UserWidget = Cast<UUserWidget>(Widget))
		{
			Obj->SetBoolField(TEXT("is_in_viewport"), UserWidget->IsInViewport());
		}

		const FGeometry& Geo = Widget->GetCachedGeometry();
		const FVector2D AbsPos = Geo.GetAbsolutePosition();
		const FVector2D AbsSize = Geo.GetAbsoluteSize();
		TSharedRef<FJsonObject> GeoObj = MakeShared<FJsonObject>();
		GeoObj->SetNumberField(TEXT("x"), AbsPos.X);
		GeoObj->SetNumberField(TEXT("y"), AbsPos.Y);
		GeoObj->SetNumberField(TEXT("width"), AbsSize.X);
		GeoObj->SetNumberField(TEXT("height"), AbsSize.Y);
		Obj->SetObjectField(TEXT("geometry"), GeoObj);

		if (const UTextBlock* TextBlock = Cast<UTextBlock>(Widget))
		{
			Obj->SetStringField(TEXT("text"), TruncateString(TextBlock->GetText().ToString(), MaxStrLen));
		}
		else if (const URichTextBlock* RichText = Cast<URichTextBlock>(Widget))
		{
			Obj->SetStringField(TEXT("text"), TruncateString(RichText->GetText().ToString(), MaxStrLen));
		}
		else if (const UEditableTextBox* Editable = Cast<UEditableTextBox>(Widget))
		{
			Obj->SetStringField(TEXT("text"), TruncateString(Editable->GetText().ToString(), MaxStrLen));
		}

		if (Depth < MaxDepth && InOutCount < MaxWidgets)
		{
			TArray<TSharedPtr<FJsonValue>> ChildrenJson;
			if (const UPanelWidget* Panel = Cast<UPanelWidget>(Widget))
			{
				const int32 ChildCount = Panel->GetChildrenCount();
				for (int32 i = 0; i < ChildCount && InOutCount < MaxWidgets; ++i)
				{
					if (UWidget* Child = Panel->GetChildAt(i))
					{
						++InOutCount;
						ChildrenJson.Add(MakeShared<FJsonValueObject>(BuildWidgetJson(Child, Depth + 1, MaxDepth, InOutCount, MaxWidgets, MaxStrLen)));
					}
				}
			}
			else if (const UUserWidget* NestedUserWidget = Cast<UUserWidget>(Widget))
			{
				if (NestedUserWidget->WidgetTree && NestedUserWidget->WidgetTree->RootWidget)
				{
					++InOutCount;
					ChildrenJson.Add(MakeShared<FJsonValueObject>(
						BuildWidgetJson(NestedUserWidget->WidgetTree->RootWidget, Depth + 1, MaxDepth, InOutCount, MaxWidgets, MaxStrLen)));
				}
			}

			if (!ChildrenJson.IsEmpty())
			{
				Obj->SetArrayField(TEXT("children"), ChildrenJson);
			}
		}

		return Obj;
	}

	UWidget* FindWidgetInWorld(UWorld* World, const FString& WidgetPathOrName)
	{
		if (UWidget* Direct = FindObject<UWidget>(nullptr, *WidgetPathOrName))
		{
			if (IsValid(Direct) && (!World || Direct->GetWorld() == World))
			{
				return Direct;
			}
		}

		for (TObjectIterator<UWidget> It; It; ++It)
		{
			UWidget* Widget = *It;
			if (!IsValid(Widget))
			{
				continue;
			}
			if (World && Widget->GetWorld() != World)
			{
				continue;
			}
			if (Widget->GetPathName().Equals(WidgetPathOrName, ESearchCase::IgnoreCase) ||
				Widget->GetName().Equals(WidgetPathOrName, ESearchCase::IgnoreCase))
			{
				return Widget;
			}
		}
		return nullptr;
	}

	bool DownscaleBgra(
		const TArray<FColor>& SrcPixels,
		int32 SrcW,
		int32 SrcH,
		int32 MaxWidth,
		TArray<FColor>& OutPixels,
		int32& OutW,
		int32& OutH)
	{
		if (SrcW <= 0 || SrcH <= 0 || SrcPixels.Num() < SrcW * SrcH)
		{
			return false;
		}
		if (MaxWidth <= 0 || SrcW <= MaxWidth)
		{
			OutW = SrcW;
			OutH = SrcH;
			OutPixels = SrcPixels;
			return true;
		}

		const double Scale = static_cast<double>(MaxWidth) / static_cast<double>(SrcW);
		OutW = MaxWidth;
		OutH = FMath::Max(1, FMath::RoundToInt(SrcH * Scale));
		OutPixels.SetNumUninitialized(OutW * OutH);

		for (int32 Y = 0; Y < OutH; ++Y)
		{
			const int32 SrcY = FMath::Clamp(static_cast<int32>(Y / Scale), 0, SrcH - 1);
			for (int32 X = 0; X < OutW; ++X)
			{
				const int32 SrcX = FMath::Clamp(static_cast<int32>(X / Scale), 0, SrcW - 1);
				OutPixels[Y * OutW + X] = SrcPixels[SrcY * SrcW + SrcX];
			}
		}
		return true;
	}
}

UWorld* FUPyDebugEngineTools::ResolveWorld(const FString& WorldId, FString* OutResolvedId)
{
	if (!GEngine)
	{
		return nullptr;
	}

	const TIndirectArray<FWorldContext>& Contexts = GEngine->GetWorldContexts();
	if (!WorldId.IsEmpty())
	{
		for (int32 Idx = 0; Idx < Contexts.Num(); ++Idx)
		{
			const FWorldContext& Ctx = Contexts[Idx];
			UWorld* World = Ctx.World();
			if (!World)
			{
				continue;
			}
			const FString HandleStr = Ctx.ContextHandle.ToString();
			if (HandleStr.Equals(WorldId, ESearchCase::IgnoreCase) ||
				World->GetName().Equals(WorldId, ESearchCase::IgnoreCase) ||
				FString::FromInt(Idx) == WorldId)
			{
				if (OutResolvedId)
				{
					*OutResolvedId = HandleStr;
				}
				return World;
			}
		}
		return nullptr;
	}

	// Default preference: active PIE world -> Game world -> Editor world -> any valid world.
	UWorld* BestWorld = nullptr;
	FString BestId;
	int32 BestPriority = -1;

	for (const FWorldContext& Ctx : Contexts)
	{
		UWorld* World = Ctx.World();
		if (!World)
		{
			continue;
		}
		int32 Priority = 0;
		if (Ctx.WorldType == EWorldType::PIE) Priority = 4;
		else if (Ctx.WorldType == EWorldType::Game) Priority = 3;
		else if (Ctx.WorldType == EWorldType::Editor) Priority = 2;
		else if (Ctx.WorldType == EWorldType::GamePreview) Priority = 1;

		if (Priority > BestPriority)
		{
			BestPriority = Priority;
			BestWorld = World;
			BestId = Ctx.ContextHandle.ToString();
		}
	}

	if (OutResolvedId)
	{
		*OutResolvedId = BestId;
	}
	return BestWorld;
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleRuntimeStatus(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("session_id"), FUnrealPythonDebugModule::Get().GetSessionId());
	Out->SetNumberField(TEXT("pid"), static_cast<double>(FPlatformProcess::GetCurrentProcessId()));
	Out->SetStringField(TEXT("project"), FApp::GetProjectName());
	Out->SetNumberField(TEXT("frame_counter"), static_cast<double>(GFrameCounter));
	Out->SetNumberField(TEXT("uptime_sec"), FPlatformTime::Seconds() - GStartTime);
	const double DeltaSec = FApp::GetDeltaTime();
	Out->SetNumberField(TEXT("delta_seconds"), DeltaSec);
	Out->SetNumberField(TEXT("fps"), DeltaSec > 1e-6 ? (1.0 / DeltaSec) : 0.0);
	Out->SetBoolField(TEXT("can_render"), FApp::CanEverRender());
	Out->SetBoolField(TEXT("python_initialized"), Py_IsInitialized() != 0);
	Out->SetNumberField(TEXT("python_owned_objects"), UUPyManager::Get()->GetPythonOwnedObjectCount());
	Out->SetNumberField(TEXT("latest_log_seq"), Dispatcher && Dispatcher->GetLogCapture() ? static_cast<double>(Dispatcher->GetLogCapture()->GetLatestSeq()) : 0.0);

	TArray<TSharedPtr<FJsonValue>> WorldsJson;
	if (GEngine)
	{
		for (const FWorldContext& Ctx : GEngine->GetWorldContexts())
		{
			UWorld* World = Ctx.World();
			if (!World)
			{
				continue;
			}
			TSharedRef<FJsonObject> W = MakeShared<FJsonObject>();
			W->SetStringField(TEXT("world_id"), Ctx.ContextHandle.ToString());
			W->SetStringField(TEXT("map_name"), World->GetMapName());
			W->SetStringField(TEXT("world_type"), UPyDebugEngineInternal::WorldTypeToString(Ctx.WorldType));
			W->SetStringField(TEXT("net_mode"), UPyDebugEngineInternal::NetModeToString(World->GetNetMode()));
			W->SetBoolField(TEXT("is_paused"), World->IsPaused());
			W->SetNumberField(TEXT("time_dilation"), UGameplayStatics::GetGlobalTimeDilation(World));
			W->SetNumberField(TEXT("game_time"), World->GetTimeSeconds());
			W->SetNumberField(TEXT("actor_count"), World->GetActorCount());

			const UUPyGameInstance* PyGI = Cast<UUPyGameInstance>(World->GetGameInstance());
			W->SetBoolField(TEXT("has_py_game_instance"), PyGI != nullptr);
			if (PyGI)
			{
				W->SetStringField(TEXT("py_game_instance_module"), PyGI->GetGameInstanceModuleName());
			}
			WorldsJson.Add(MakeShared<FJsonValueObject>(W));
		}
	}
	Out->SetArrayField(TEXT("worlds"), WorldsJson);
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleRuntimeControl(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	FString Action;
	if (!Params->TryGetStringField(TEXT("action"), Action) || Action.IsEmpty())
	{
		return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required parameter 'action'."));
	}
	Action = Action.ToLower();

	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);

#if WITH_EDITOR
	if (Action == TEXT("start_pie"))
	{
		if (!GEditor)
		{
			return UPyDebugEngineInternal::MakeError(-32010, TEXT("GEditor is not available in this target."));
		}
		FRequestPlaySessionParams PlayParams;
		GEditor->RequestPlaySession(PlayParams);
		TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
		Out->SetStringField(TEXT("action"), Action);
		Out->SetBoolField(TEXT("requested"), true);
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}
	if (Action == TEXT("stop_pie"))
	{
		if (!GEditor)
		{
			return UPyDebugEngineInternal::MakeError(-32010, TEXT("GEditor is not available in this target."));
		}
		GEditor->RequestEndPlayMap();
		TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
		Out->SetStringField(TEXT("action"), Action);
		Out->SetBoolField(TEXT("requested"), true);
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}
#endif

	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);
	if (!World)
	{
		return UPyDebugEngineInternal::MakeError(
			-32011,
			FString::Printf(TEXT("Target world '%s' not found."), *WorldId),
			TEXT("Call runtime_get_status to inspect available world_id values."));
	}

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("action"), Action);
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);

	if (Action == TEXT("pause"))
	{
		UGameplayStatics::SetGamePaused(World, true);
		Out->SetBoolField(TEXT("is_paused"), World->IsPaused());
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}
	if (Action == TEXT("resume"))
	{
		UGameplayStatics::SetGamePaused(World, false);
		Out->SetBoolField(TEXT("is_paused"), World->IsPaused());
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}
	if (Action == TEXT("step_frames"))
	{
		int32 Frames = 1;
		Params->TryGetNumberField(TEXT("frames"), Frames);
		Frames = FMath::Clamp(Frames, 1, 120);
		Dispatcher->RequestStepFrames(World, Frames);
		Out->SetNumberField(TEXT("frames"), Frames);
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}
	if (Action == TEXT("set_time_dilation"))
	{
		double Scale = 1.0;
		if (!Params->TryGetNumberField(TEXT("scale"), Scale))
		{
			return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required numeric parameter 'scale' for set_time_dilation."));
		}
		const float ClampedScale = static_cast<float>(FMath::Clamp(Scale, 0.01, 20.0));
		UGameplayStatics::SetGlobalTimeDilation(World, ClampedScale);
		Out->SetNumberField(TEXT("time_dilation"), UGameplayStatics::GetGlobalTimeDilation(World));
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}
	if (Action == TEXT("restart_level"))
	{
		FString MapName = World->GetMapName();
		MapName.RemoveFromStart(World->StreamingLevelsPrefix);
		UGameplayStatics::OpenLevel(World, FName(*MapName));
		Out->SetStringField(TEXT("map_name"), MapName);
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}

	return UPyDebugEngineInternal::MakeError(
		-32602,
		FString::Printf(TEXT("Unsupported runtime_control action '%s'."), *Action),
		TEXT("Valid actions: pause, resume, step_frames, set_time_dilation, restart_level, start_pie, stop_pie."));
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleLogQuery(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	if (!Dispatcher || !Dispatcher->GetLogCapture())
	{
		return UPyDebugEngineInternal::MakeError(-32000, TEXT("Log capture is not initialized."));
	}

	FUPyDebugLogQuery Query;
	double SinceSeqDouble = 0.0;
	if (Params->TryGetNumberField(TEXT("since_seq"), SinceSeqDouble) && SinceSeqDouble > 0.0)
	{
		Query.SinceSeq = static_cast<uint64>(SinceSeqDouble);
	}
	Params->TryGetStringField(TEXT("category"), Query.CategoryFilter);
	Params->TryGetStringField(TEXT("min_verbosity"), Query.MinVerbosity);
	Params->TryGetStringField(TEXT("contains"), Query.ContainsFilter);
	Params->TryGetStringField(TEXT("regex"), Query.RegexFilter);
	Params->TryGetNumberField(TEXT("limit"), Query.Limit);

	TArray<FUPyDebugLogEntry> Entries;
	uint64 LatestSeq = 0;
	bool bTruncated = false;
	Dispatcher->GetLogCapture()->Query(Query, Entries, LatestSeq, bTruncated);

	TArray<TSharedPtr<FJsonValue>> EntriesJson;
	EntriesJson.Reserve(Entries.Num());
	uint64 LastReturnedSeq = Query.SinceSeq;
	for (const FUPyDebugLogEntry& Entry : Entries)
	{
		TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
		Item->SetNumberField(TEXT("seq"), static_cast<double>(Entry.Seq));
		Item->SetNumberField(TEXT("frame"), static_cast<double>(Entry.Frame));
		Item->SetNumberField(TEXT("timestamp"), Entry.TimestampSeconds);
		Item->SetStringField(TEXT("category"), Entry.Category.ToString());
		Item->SetStringField(TEXT("verbosity"), FUPyDebugLogCapture::VerbosityToString(Entry.Verbosity));
		Item->SetStringField(TEXT("message"), UPyDebugEngineInternal::TruncateString(Entry.Message, 2000));
		EntriesJson.Add(MakeShared<FJsonValueObject>(Item));
		LastReturnedSeq = Entry.Seq;
	}

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetArrayField(TEXT("entries"), EntriesJson);
	Out->SetNumberField(TEXT("count"), EntriesJson.Num());
	Out->SetNumberField(TEXT("next_seq"), static_cast<double>(LastReturnedSeq));
	Out->SetNumberField(TEXT("latest_seq"), static_cast<double>(LatestSeq));
	Out->SetBoolField(TEXT("truncated"), bTruncated);
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleConsoleExec(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	FString CVarName;
	if (Params->TryGetStringField(TEXT("cvar"), CVarName) && !CVarName.IsEmpty())
	{
		IConsoleVariable* CVar = IConsoleManager::Get().FindConsoleVariable(*CVarName);
		if (!CVar)
		{
			return UPyDebugEngineInternal::MakeError(-32012, FString::Printf(TEXT("Console variable '%s' not found."), *CVarName));
		}

		FString NewValue;
		if (Params->TryGetStringField(TEXT("cvar_value"), NewValue))
		{
			CVar->Set(*NewValue, ECVF_SetByConsole);
		}

		TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
		Out->SetStringField(TEXT("cvar"), CVarName);
		Out->SetStringField(TEXT("value"), CVar->GetString());
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}

	FString Command;
	if (!Params->TryGetStringField(TEXT("command"), Command) || Command.IsEmpty())
	{
		return UPyDebugEngineInternal::MakeError(-32602, TEXT("Provide either 'command' or 'cvar'."));
	}

	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);

	FStringOutputDevice Capture;
	const bool bHandled = GEngine ? GEngine->Exec(World, *Command, Capture) : false;

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("command"), Command);
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);
	Out->SetBoolField(TEXT("handled"), bHandled);
	Out->SetStringField(TEXT("output"), UPyDebugEngineInternal::TruncateString(Capture, 8000));
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleWorldQueryActors(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);
	if (!World)
	{
		return UPyDebugEngineInternal::MakeError(-32011, TEXT("No active world found."), TEXT("Call runtime_get_status to inspect worlds."));
	}

	FString ClassFilter;
	FString NameFilter;
	FString TagFilter;
	Params->TryGetStringField(TEXT("class_filter"), ClassFilter);
	Params->TryGetStringField(TEXT("name_filter"), NameFilter);
	Params->TryGetStringField(TEXT("tag_filter"), TagFilter);

	int32 Offset = 0;
	int32 Limit = 50;
	Params->TryGetNumberField(TEXT("offset"), Offset);
	Params->TryGetNumberField(TEXT("limit"), Limit);
	Offset = FMath::Max(0, Offset);
	Limit = FMath::Clamp(Limit, 1, 200);

	bool bUseRadius = false;
	FVector Center = FVector::ZeroVector;
	double Radius = 0.0;
	const TSharedPtr<FJsonObject>* NearObj = nullptr;
	if (Params->TryGetObjectField(TEXT("near_location"), NearObj) && NearObj && NearObj->IsValid())
	{
		(*NearObj)->TryGetNumberField(TEXT("x"), Center.X);
		(*NearObj)->TryGetNumberField(TEXT("y"), Center.Y);
		(*NearObj)->TryGetNumberField(TEXT("z"), Center.Z);
		if (Params->TryGetNumberField(TEXT("radius"), Radius) && Radius > 0.0)
		{
			bUseRadius = true;
		}
	}

	const double RadiusSq = Radius * Radius;
	int32 TotalMatched = 0;
	TArray<TSharedPtr<FJsonValue>> ActorsJson;

	for (TActorIterator<AActor> It(World); It; ++It)
	{
		AActor* Actor = *It;
		if (!IsValid(Actor))
		{
			continue;
		}

		const FString ClassName = Actor->GetClass()->GetName();
		if (!ClassFilter.IsEmpty() && !ClassName.Contains(ClassFilter, ESearchCase::IgnoreCase))
		{
			continue;
		}

		const FString ActorName = Actor->GetName();
		const FString ActorPath = Actor->GetPathName();
#if WITH_EDITOR
		const FString ActorLabel = Actor->GetActorLabel();
#else
		const FString ActorLabel = ActorName;
#endif
		if (!NameFilter.IsEmpty() &&
			!ActorName.Contains(NameFilter, ESearchCase::IgnoreCase) &&
			!ActorLabel.Contains(NameFilter, ESearchCase::IgnoreCase) &&
			!ActorPath.Contains(NameFilter, ESearchCase::IgnoreCase))
		{
			continue;
		}

		if (!TagFilter.IsEmpty() && !Actor->ActorHasTag(FName(*TagFilter)))
		{
			continue;
		}

		const FVector Loc = Actor->GetActorLocation();
		if (bUseRadius && FVector::DistSquared(Loc, Center) > RadiusSq)
		{
			continue;
		}

		if (TotalMatched >= Offset && ActorsJson.Num() < Limit)
		{
			TSharedRef<FJsonObject> Item = MakeShared<FJsonObject>();
			Item->SetStringField(TEXT("name"), ActorName);
			Item->SetStringField(TEXT("label"), ActorLabel);
			Item->SetStringField(TEXT("path"), ActorPath);
			Item->SetStringField(TEXT("class"), ClassName);
			Item->SetObjectField(TEXT("location"), UPyDebugEngineInternal::MakeVectorJson(Loc));
			Item->SetObjectField(TEXT("rotation"), UPyDebugEngineInternal::MakeRotatorJson(Actor->GetActorRotation()));
			Item->SetObjectField(TEXT("scale"), UPyDebugEngineInternal::MakeVectorJson(Actor->GetActorScale3D()));
			Item->SetBoolField(TEXT("hidden"), Actor->IsHidden());
			Item->SetNumberField(TEXT("components_count"), Actor->GetComponents().Num());

			TArray<TSharedPtr<FJsonValue>> TagsJson;
			for (const FName& Tag : Actor->Tags)
			{
				TagsJson.Add(MakeShared<FJsonValueString>(Tag.ToString()));
			}
			Item->SetArrayField(TEXT("tags"), TagsJson);
			ActorsJson.Add(MakeShared<FJsonValueObject>(Item));
		}
		++TotalMatched;
	}

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);
	Out->SetNumberField(TEXT("total_matched"), TotalMatched);
	Out->SetNumberField(TEXT("offset"), Offset);
	Out->SetNumberField(TEXT("count"), ActorsJson.Num());
	Out->SetBoolField(TEXT("has_more"), (Offset + ActorsJson.Num()) < TotalMatched);
	Out->SetArrayField(TEXT("actors"), ActorsJson);
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleActorInspect(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	FString ActorRef;
	if (!Params->TryGetStringField(TEXT("actor"), ActorRef) || ActorRef.IsEmpty())
	{
		return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required parameter 'actor' (object path, name, or label)."));
	}

	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);

	AActor* Target = FindObject<AActor>(nullptr, *ActorRef);
	if (!IsValid(Target) && World)
	{
		for (TActorIterator<AActor> It(World); It; ++It)
		{
			AActor* Candidate = *It;
			if (!IsValid(Candidate))
			{
				continue;
			}
#if WITH_EDITOR
			const bool bLabelMatch = Candidate->GetActorLabel().Equals(ActorRef, ESearchCase::IgnoreCase);
#else
			const bool bLabelMatch = false;
#endif
			if (Candidate->GetName().Equals(ActorRef, ESearchCase::IgnoreCase) ||
				Candidate->GetPathName().Equals(ActorRef, ESearchCase::IgnoreCase) ||
				bLabelMatch)
			{
				Target = Candidate;
				break;
			}
		}
	}

	if (!IsValid(Target))
	{
		return UPyDebugEngineInternal::MakeError(
			-32013,
			FString::Printf(TEXT("Actor '%s' not found or was destroyed."), *ActorRef),
			TEXT("Call world_query_actors to get valid actor paths."));
	}

	FString PropertyFilter;
	Params->TryGetStringField(TEXT("property_filter"), PropertyFilter);
	int32 MaxProperties = 60;
	int32 MaxStrLen = 400;
	Params->TryGetNumberField(TEXT("max_properties"), MaxProperties);
	Params->TryGetNumberField(TEXT("max_str_len"), MaxStrLen);
	MaxProperties = FMath::Clamp(MaxProperties, 1, 300);
	MaxStrLen = FMath::Clamp(MaxStrLen, 32, 4000);

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);
	Out->SetStringField(TEXT("name"), Target->GetName());
	Out->SetStringField(TEXT("path"), Target->GetPathName());
	Out->SetStringField(TEXT("class"), Target->GetClass()->GetPathName());
	Out->SetObjectField(TEXT("location"), UPyDebugEngineInternal::MakeVectorJson(Target->GetActorLocation()));
	Out->SetObjectField(TEXT("rotation"), UPyDebugEngineInternal::MakeRotatorJson(Target->GetActorRotation()));
	Out->SetObjectField(TEXT("scale"), UPyDebugEngineInternal::MakeVectorJson(Target->GetActorScale3D()));
	Out->SetBoolField(TEXT("hidden"), Target->IsHidden());
	Out->SetBoolField(TEXT("tick_enabled"), Target->IsActorTickEnabled());

	TArray<TSharedPtr<FJsonValue>> TagsJson;
	for (const FName& Tag : Target->Tags)
	{
		TagsJson.Add(MakeShared<FJsonValueString>(Tag.ToString()));
	}
	Out->SetArrayField(TEXT("tags"), TagsJson);

	TArray<TSharedPtr<FJsonValue>> ComponentsJson;
	for (UActorComponent* Comp : Target->GetComponents())
	{
		if (!IsValid(Comp))
		{
			continue;
		}
		TSharedRef<FJsonObject> CompObj = MakeShared<FJsonObject>();
		CompObj->SetStringField(TEXT("name"), Comp->GetName());
		CompObj->SetStringField(TEXT("path"), Comp->GetPathName());
		CompObj->SetStringField(TEXT("class"), Comp->GetClass()->GetName());
		CompObj->SetBoolField(TEXT("is_active"), Comp->IsActive());
		if (const USceneComponent* SceneComp = Cast<USceneComponent>(Comp))
		{
			CompObj->SetObjectField(TEXT("world_location"), UPyDebugEngineInternal::MakeVectorJson(SceneComp->GetComponentLocation()));
			CompObj->SetBoolField(TEXT("visible"), SceneComp->IsVisible());
		}
		ComponentsJson.Add(MakeShared<FJsonValueObject>(CompObj));
	}
	Out->SetArrayField(TEXT("components"), ComponentsJson);

	TSharedRef<FJsonObject> PropsJson = MakeShared<FJsonObject>();
	int32 ExportedProps = 0;
	bool bPropsTruncated = false;
	for (TFieldIterator<FProperty> PropIt(Target->GetClass()); PropIt; ++PropIt)
	{
		FProperty* Prop = *PropIt;
		if (!Prop || Prop->HasAnyPropertyFlags(CPF_Deprecated))
		{
			continue;
		}
		const FString PropName = Prop->GetName();
		if (!PropertyFilter.IsEmpty() && !PropName.Contains(PropertyFilter, ESearchCase::IgnoreCase))
		{
			continue;
		}
		if (ExportedProps >= MaxProperties)
		{
			bPropsTruncated = true;
			break;
		}

		FString ExportedValue;
		const void* ValuePtr = Prop->ContainerPtrToValuePtr<void>(Target);
		Prop->ExportTextItem_Direct(ExportedValue, ValuePtr, nullptr, Target, PPF_None);
		PropsJson->SetStringField(PropName, UPyDebugEngineInternal::TruncateString(ExportedValue, MaxStrLen));
		++ExportedProps;
	}
	Out->SetObjectField(TEXT("properties"), PropsJson);
	Out->SetBoolField(TEXT("properties_truncated"), bPropsTruncated);
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleUIInspectWidgets(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);
	if (!World)
	{
		return UPyDebugEngineInternal::MakeError(-32011, TEXT("No active world found."));
	}

	bool bIncludeNonViewport = false;
	Params->TryGetBoolField(TEXT("include_non_viewport"), bIncludeNonViewport);
	FString NameFilter;
	Params->TryGetStringField(TEXT("name_filter"), NameFilter);
	int32 MaxDepth = 4;
	int32 MaxWidgets = 200;
	int32 MaxStrLen = 300;
	Params->TryGetNumberField(TEXT("max_depth"), MaxDepth);
	Params->TryGetNumberField(TEXT("max_widgets"), MaxWidgets);
	Params->TryGetNumberField(TEXT("max_str_len"), MaxStrLen);
	MaxDepth = FMath::Clamp(MaxDepth, 0, 12);
	MaxWidgets = FMath::Clamp(MaxWidgets, 1, 1000);
	MaxStrLen = FMath::Clamp(MaxStrLen, 32, 2000);

	TArray<TSharedPtr<FJsonValue>> WidgetsJson;
	int32 TotalCount = 0;

	for (TObjectIterator<UUserWidget> It; It; ++It)
	{
		UUserWidget* Widget = *It;
		if (!IsValid(Widget) || Widget->HasAnyFlags(RF_ClassDefaultObject | RF_ArchetypeObject))
		{
			continue;
		}
		if (Widget->GetWorld() != World)
		{
			continue;
		}
		if (!bIncludeNonViewport && !Widget->IsInViewport())
		{
			continue;
		}
		if (!NameFilter.IsEmpty() &&
			!Widget->GetName().Contains(NameFilter, ESearchCase::IgnoreCase) &&
			!Widget->GetClass()->GetName().Contains(NameFilter, ESearchCase::IgnoreCase))
		{
			continue;
		}
		if (TotalCount >= MaxWidgets)
		{
			break;
		}
		++TotalCount;
		WidgetsJson.Add(MakeShared<FJsonValueObject>(
			UPyDebugEngineInternal::BuildWidgetJson(Widget, 0, MaxDepth, TotalCount, MaxWidgets, MaxStrLen)));
	}

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);
	Out->SetNumberField(TEXT("root_widget_count"), WidgetsJson.Num());
	Out->SetNumberField(TEXT("total_widgets_serialized"), TotalCount);
	Out->SetBoolField(TEXT("truncated"), TotalCount >= MaxWidgets);
	Out->SetArrayField(TEXT("widgets"), WidgetsJson);
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleViewportCapture(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	if (!FApp::CanEverRender())
	{
		return UPyDebugEngineInternal::MakeError(
			-32014,
			TEXT("Viewport capture is unavailable in headless / NullRHI mode."),
			TEXT("Run without -nullrhi to capture rendered frames."));
	}

	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);
	if (!World || !World->GetGameViewport() || !World->GetGameViewport()->Viewport)
	{
		return UPyDebugEngineInternal::MakeError(
			-32014,
			TEXT("No active GameViewport available for capture."),
			TEXT("Start PIE or Standalone game before calling viewport_capture."));
	}

	FViewport* Viewport = World->GetGameViewport()->Viewport;
	FIntPoint Size = Viewport->GetSizeXY();
	if (Size.X <= 0 || Size.Y <= 0)
	{
		return UPyDebugEngineInternal::MakeError(-32014, TEXT("Viewport size is zero."));
	}

	bool bIncludeUI = true;
	Params->TryGetBoolField(TEXT("include_ui"), bIncludeUI);

	TArray<FColor> Pixels;
	bool bCaptured = false;
	if (bIncludeUI && FSlateApplication::IsInitialized())
	{
		TSharedPtr<SWidget> ViewportWidget = World->GetGameViewport()->GetGameViewportWidget();
		if (ViewportWidget.IsValid())
		{
			FIntVector SlateSize = FIntVector::ZeroValue;
			if (FSlateApplication::Get().TakeScreenshot(ViewportWidget.ToSharedRef(), Pixels, SlateSize) &&
				SlateSize.X > 0 && SlateSize.Y > 0 && Pixels.Num() >= SlateSize.X * SlateSize.Y)
			{
				Size = FIntPoint(SlateSize.X, SlateSize.Y);
				bCaptured = true;
			}
		}
	}

	if (!bCaptured)
	{
		if (!Viewport->ReadPixels(Pixels) || Pixels.Num() < Size.X * Size.Y)
		{
			return UPyDebugEngineInternal::MakeError(-32014, TEXT("Failed to read pixels from viewport."));
		}
	}

	for (FColor& Px : Pixels)
	{
		Px.A = 255;
	}

	int32 MaxWidth = 1280;
	Params->TryGetNumberField(TEXT("max_width"), MaxWidth);
	MaxWidth = FMath::Clamp(MaxWidth, 64, 3840);

	bool bIncludeBase64 = false;
	Params->TryGetBoolField(TEXT("include_base64"), bIncludeBase64);

	TArray<FColor> ScaledPixels;
	int32 OutW = 0;
	int32 OutH = 0;
	if (!UPyDebugEngineInternal::DownscaleBgra(Pixels, Size.X, Size.Y, MaxWidth, ScaledPixels, OutW, OutH))
	{
		return UPyDebugEngineInternal::MakeError(-32014, TEXT("Failed to scale captured pixels."));
	}

	IImageWrapperModule& ImageWrapperModule = FModuleManager::LoadModuleChecked<IImageWrapperModule>(TEXT("ImageWrapper"));
	TSharedPtr<IImageWrapper> ImageWrapper = ImageWrapperModule.CreateImageWrapper(EImageFormat::PNG);
	if (!ImageWrapper.IsValid() || !ImageWrapper->SetRaw(ScaledPixels.GetData(), ScaledPixels.Num() * sizeof(FColor), OutW, OutH, ERGBFormat::BGRA, 8))
	{
		return UPyDebugEngineInternal::MakeError(-32014, TEXT("Failed to encode PNG image."));
	}

	const TArray64<uint8>& PngBytes = ImageWrapper->GetCompressed(100);
	const FString CaptureDir = FPaths::ConvertRelativePathToFull(FPaths::Combine(FPaths::ProjectSavedDir(), TEXT("UnrealPythonDebug"), TEXT("captures")));
	IFileManager::Get().MakeDirectory(*CaptureDir, true);

	const FString FileName = FString::Printf(TEXT("capture_%s_f%llu.png"), *FDateTime::UtcNow().ToString(TEXT("%Y%m%d_%H%M%S")), static_cast<unsigned long long>(GFrameCounter));
	const FString FilePath = FPaths::Combine(CaptureDir, FileName);
	if (!FFileHelper::SaveArrayToFile(PngBytes, *FilePath))
	{
		return UPyDebugEngineInternal::MakeError(-32014, FString::Printf(TEXT("Failed to save capture to '%s'."), *FilePath));
	}

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);
	Out->SetStringField(TEXT("file_path"), FilePath);
	Out->SetNumberField(TEXT("width"), OutW);
	Out->SetNumberField(TEXT("height"), OutH);
	Out->SetNumberField(TEXT("bytes"), static_cast<double>(PngBytes.Num()));
	Out->SetNumberField(TEXT("frame"), static_cast<double>(GFrameCounter));
	if (bIncludeBase64 && PngBytes.Num() <= 2 * 1024 * 1024)
	{
		Out->SetStringField(TEXT("base64_png"), FBase64::Encode(PngBytes.GetData(), static_cast<uint32>(PngBytes.Num())));
	}
	return UPyDebugEngineInternal::MakeSuccess(Out);
}

FUPyDebugRpcResponse FUPyDebugEngineTools::HandleInputSimulate(FUPyDebugDispatcher* Dispatcher, const TSharedPtr<FJsonObject>& Params)
{
	FString Action;
	if (!Params->TryGetStringField(TEXT("action"), Action) || Action.IsEmpty())
	{
		return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required parameter 'action'."));
	}
	Action = Action.ToLower();

	FString WorldId;
	Params->TryGetStringField(TEXT("world_id"), WorldId);
	FString ResolvedWorldId;
	UWorld* World = ResolveWorld(WorldId, &ResolvedWorldId);
	if (!World)
	{
		return UPyDebugEngineInternal::MakeError(-32011, TEXT("No active world found."));
	}

	int32 PlayerIndex = 0;
	Params->TryGetNumberField(TEXT("player_index"), PlayerIndex);

	TSharedRef<FJsonObject> Out = MakeShared<FJsonObject>();
	Out->SetStringField(TEXT("action"), Action);
	Out->SetStringField(TEXT("world_id"), ResolvedWorldId);

	if (Action == TEXT("key_press") || Action == TEXT("key_down") || Action == TEXT("key_up") || Action == TEXT("axis"))
	{
		FString KeyName;
		if (!Params->TryGetStringField(TEXT("key"), KeyName) || KeyName.IsEmpty())
		{
			return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required parameter 'key'."));
		}

		APlayerController* PC = UGameplayStatics::GetPlayerController(World, PlayerIndex);
		if (!PC)
		{
			return UPyDebugEngineInternal::MakeError(-32015, FString::Printf(TEXT("PlayerController[%d] not found."), PlayerIndex));
		}

		const FKey Key(*KeyName);
		if (!Key.IsValid())
		{
			return UPyDebugEngineInternal::MakeError(-32602, FString::Printf(TEXT("Invalid FKey name '%s'."), *KeyName));
		}

		bool bHandled = false;
		if (Action == TEXT("axis"))
		{
			double Value = 0.0;
			Params->TryGetNumberField(TEXT("value"), Value);
			bHandled = PC->InputKey(FInputKeyParams(Key, Value, FApp::GetDeltaTime(), 1, false));
		}
		else if (Action == TEXT("key_down"))
		{
			bHandled = PC->InputKey(FInputKeyParams(Key, IE_Pressed, 1.0, false));
		}
		else if (Action == TEXT("key_up"))
		{
			bHandled = PC->InputKey(FInputKeyParams(Key, IE_Released, 0.0, false));
		}
		else
		{
			const bool bDown = PC->InputKey(FInputKeyParams(Key, IE_Pressed, 1.0, false));
			const bool bUp = PC->InputKey(FInputKeyParams(Key, IE_Released, 0.0, false));
			bHandled = bDown || bUp;
		}

		Out->SetStringField(TEXT("key"), KeyName);
		Out->SetBoolField(TEXT("handled"), bHandled);
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}

	if (Action == TEXT("click_widget"))
	{
		FString WidgetRef;
		if (!Params->TryGetStringField(TEXT("widget"), WidgetRef) || WidgetRef.IsEmpty())
		{
			return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required parameter 'widget' (path or name)."));
		}

		UWidget* TargetWidget = UPyDebugEngineInternal::FindWidgetInWorld(World, WidgetRef);
		if (!IsValid(TargetWidget))
		{
			return UPyDebugEngineInternal::MakeError(
				-32016,
				FString::Printf(TEXT("Widget '%s' not found in world '%s'."), *WidgetRef, *ResolvedWorldId),
				TEXT("Call ui_inspect_widgets to discover active widget paths."));
		}

		Out->SetStringField(TEXT("widget_path"), TargetWidget->GetPathName());
		if (UButton* Button = Cast<UButton>(TargetWidget))
		{
			Button->OnClicked.Broadcast();
			Out->SetStringField(TEXT("method"), TEXT("UButton.OnClicked.Broadcast"));
			Out->SetBoolField(TEXT("handled"), true);
			return UPyDebugEngineInternal::MakeSuccess(Out);
		}

		if (FSlateApplication::IsInitialized())
		{
			const FGeometry& Geo = TargetWidget->GetCachedGeometry();
			const FVector2D Center = Geo.GetAbsolutePosition() + Geo.GetAbsoluteSize() * 0.5;
			FSlateApplication& SlateApp = FSlateApplication::Get();
			TSet<FKey> PressedButtons;
			PressedButtons.Add(EKeys::LeftMouseButton);
			FPointerEvent DownEvt(0, Center, Center, PressedButtons, EKeys::LeftMouseButton, 0.0f, FModifierKeysState());
			SlateApp.ProcessMouseButtonDownEvent(nullptr, DownEvt);
			TSet<FKey> EmptyButtons;
			FPointerEvent UpEvt(0, Center, Center, EmptyButtons, EKeys::LeftMouseButton, 0.0f, FModifierKeysState());
			SlateApp.ProcessMouseButtonUpEvent(UpEvt);
			Out->SetStringField(TEXT("method"), TEXT("SlateMouseClick"));
			Out->SetBoolField(TEXT("handled"), true);
			return UPyDebugEngineInternal::MakeSuccess(Out);
		}

		return UPyDebugEngineInternal::MakeError(-32016, TEXT("Widget is not a UButton and SlateApplication is not initialized."));
	}

	if (Action == TEXT("click_screen"))
	{
		if (!FSlateApplication::IsInitialized())
		{
			return UPyDebugEngineInternal::MakeError(-32016, TEXT("SlateApplication is not initialized (headless mode)."));
		}
		double X = 0.0;
		double Y = 0.0;
		if (!Params->TryGetNumberField(TEXT("x"), X) || !Params->TryGetNumberField(TEXT("y"), Y))
		{
			return UPyDebugEngineInternal::MakeError(-32602, TEXT("Missing required numeric parameters 'x' and 'y'."));
		}

		FString ButtonName = TEXT("LeftMouseButton");
		Params->TryGetStringField(TEXT("button"), ButtonName);
		const FKey MouseKey(*ButtonName);
		const FVector2D ScreenPos(X, Y);

		FSlateApplication& SlateApp = FSlateApplication::Get();
		TSet<FKey> PressedButtons;
		PressedButtons.Add(MouseKey);
		FPointerEvent MoveEvt(0, ScreenPos, ScreenPos, TSet<FKey>(), EKeys::Invalid, 0.0f, FModifierKeysState());
		SlateApp.ProcessMouseMoveEvent(MoveEvt);
		FPointerEvent DownEvt(0, ScreenPos, ScreenPos, PressedButtons, MouseKey, 0.0f, FModifierKeysState());
		SlateApp.ProcessMouseButtonDownEvent(nullptr, DownEvt);
		FPointerEvent UpEvt(0, ScreenPos, ScreenPos, TSet<FKey>(), MouseKey, 0.0f, FModifierKeysState());
		SlateApp.ProcessMouseButtonUpEvent(UpEvt);

		Out->SetNumberField(TEXT("x"), X);
		Out->SetNumberField(TEXT("y"), Y);
		Out->SetBoolField(TEXT("handled"), true);
		return UPyDebugEngineInternal::MakeSuccess(Out);
	}

	return UPyDebugEngineInternal::MakeError(
		-32602,
		FString::Printf(TEXT("Unsupported input_simulate action '%s'."), *Action),
		TEXT("Valid actions: key_press, key_down, key_up, axis, click_widget, click_screen."));
}

#endif // !UE_BUILD_SHIPPING
