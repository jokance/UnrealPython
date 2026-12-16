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

		if (Target.Configuration != UnrealTargetConfiguration.Shipping)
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
		}
	}
}
