#pragma once

#if WITH_EDITOR
#include "CoreMinimal.h"

class IConsoleObject;
struct FFileChangeData;

/**
 * Watches the Python script directories in editor builds and reloads modified modules
 * through the plugin's ue_hotreload Python module.
 */
class FUPyHotReload
{
public:
	static FUPyHotReload& Get();

	/**
	 * Start watching the script directories, have the reloader track the source of the scripts in them, and register the
	 * UnrealPython.Reload console command. Commandlets do not watch: scripts are only reloaded on demand there.
	 */
	void Startup(const TArray<FString>& ScriptDirectories);

	/** Stop watching and unregister the console command. */
	void Shutdown();

	/** Reload modified scripts once their changes have settled. Called every frame on the game thread. */
	void Tick(float DeltaTime);

	/** Reload the modules of the modified scripts collected so far whose content changed. */
	void ReloadModifiedScripts();

	/** Compare every tracked script with its file and reload the modules whose file changed, whether or not the watcher reported it. */
	void ReloadAllModifiedScripts();

	/** Reload loaded Python modules by name. */
	void ReloadModules(const TArray<FString>& ModuleNames);

private:
	FUPyHotReload() = default;

	void OnDirectoryChanged(const TArray<FFileChangeData>& FileChanges);
	void OnReloadCommand(const TArray<FString>& Args);

	TArray<TPair<FString, FDelegateHandle>> WatchedDirectories;
	TSet<FString> ModifiedScripts;
	/** The watcher lost track of single files (too many changed at once), so every tracked script has to be compared with its file */
	bool bRescanRequired = false;
	double LastChangeTime = 0.0;
	IConsoleObject* ReloadCommand = nullptr;
};
#endif // WITH_EDITOR
