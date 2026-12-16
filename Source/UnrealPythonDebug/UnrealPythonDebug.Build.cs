using System.IO;
using UnrealBuildTool;

public class UnrealPythonDebug : ModuleRules
{
	public UnrealPythonDebug(ReadOnlyTargetRules Target) : base(Target)
	{
		PCHUsage = ModuleRules.PCHUsageMode.UseExplicitOrSharedPCHs;

		PublicDependencyModuleNames.AddRange(
			new[]
			{
				"Core"
			});

		if (Target.Configuration != UnrealTargetConfiguration.Shipping && Target.Configuration != UnrealTargetConfiguration.Test)
		{
			PrivateDependencyModuleNames.AddRange(
				new[]
				{
					"CoreUObject",
					"Engine",
					"UnrealPython",
					"Sockets",
					"Networking",
					"Json",
					"JsonUtilities",
					"Slate",
					"SlateCore",
					"UMG",
					"InputCore",
					"Projects",
					"ImageWrapper",
					"RenderCore",
				});

			if (Target.bBuildEditor)
			{
				PrivateDependencyModuleNames.AddRange(
					new[]
					{
						"UnrealEd",
						"LevelEditor",
					});
			}

			// Stage ue_debug_agent.py as NonUFS in non-Shipping packaged builds (Win64/Mac/iOS).
			string DebugAgentScript = Path.GetFullPath(Path.Combine(ModuleDirectory, "..", "..", "Content", "Python", "ue_debug_agent.py"));
			if (File.Exists(DebugAgentScript))
			{
				RuntimeDependencies.Add("$(PluginDir)/Content/Python/ue_debug_agent.py", StagedFileType.NonUFS);
			}
		}
	}
}
