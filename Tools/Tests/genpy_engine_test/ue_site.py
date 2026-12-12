"""After GenPy and an Editor build, run this test from a project with UnrealPython.

    UnrealEditor-Cmd <project.uproject> -game -NullRHI -Unattended -ExecCmds=quit
        -ini:Game:[UnrealPython]:ScriptPath=Plugins/UnrealPython/Tools/Tests/genpy_engine_test

Check for UPY_GENPY_PASS in the log and a clean process exit.
"""

import ue


def on_init() -> None:
    global _passed
    _passed = False


def on_tick() -> None:
    # The editor registers component element types after StartupModule.
    global _passed
    if _passed:
        return

    version = ue.KismetSystemLibrary.GetEngineVersion()
    major, minor = map(int, version.split(".")[:2])
    module = "CascadeRuntime" if (major, minor) >= (5, 9) else "Engine"
    particle_class: ue.Class = ue.ParticleSystemComponent.StaticClass()
    assert particle_class.GetPathName() == f"/Script/{module}.ParticleSystemComponent"

    component: ue.ParticleSystemComponent = ue.NewObject(ue.ParticleSystemComponent)
    assert isinstance(component, ue.FXSystemComponent)
    component.CustomTimeDilation = 1.25
    assert component.CustomTimeDilation == 1.25

    for invalid in (1, (2,)):
        try:
            ue.Map.Cast(int, str, [(1, "one"), invalid])
        except TypeError as error:
            assert "index 1" in str(error), str(error)
        else:
            raise AssertionError(f"Map.Cast accepted an invalid pair {invalid!r}")

    _passed = True


def on_shutdown() -> None:
    if _passed:
        ue.Log("UPY_GENPY_PASS")
