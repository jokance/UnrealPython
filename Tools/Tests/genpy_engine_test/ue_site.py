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
    engine = (major, minor)
    # 5.7 and 5.8 have the same wrapper paths, but different UMG bindings.
    assert hasattr(ue.TextBlock, "GetFontSize") == (engine >= (5, 8)), version
    assert hasattr(ue.TextBlock, "SetFontSize") == (engine >= (5, 8)), version

    module = "CascadeRuntime" if engine >= (5, 9) else "Engine"
    particle_class: ue.Class = ue.ParticleSystemComponent.StaticClass()
    assert particle_class.GetPathName() == f"/Script/{module}.ParticleSystemComponent"
    assert hasattr(ue.GameplayStatics, "SpawnEmitterAtLocation") == (engine < (5, 9)), version

    component: ue.ParticleSystemComponent = ue.NewObject(ue.ParticleSystemComponent)
    assert isinstance(component, ue.FXSystemComponent)
    component.CustomTimeDilation = 1.25
    assert component.CustomTimeDilation == 1.25
    assert component in ue.ObjectIterator(ue.ParticleSystemComponent)

    # The underlying FProperty constructors changed in 5.8.
    values: ue.Array[int] = ue.Array(int)
    values.Append(42)
    values *= 2
    assert values.Index(42, 1) == 1
    unique: ue.Set[int] = ue.Set(int)
    unique.Add(42)
    assert 42 in unique
    visibility: ue.Map[str, ue.ESlateVisibility] = ue.Map(str, ue.ESlateVisibility)
    visibility["panel"] = ue.ESlateVisibility.Collapsed
    assert visibility["panel"] == ue.ESlateVisibility.Collapsed

    for invalid in (1, (2,)):
        try:
            ue.Map.Cast(int, str, [(1, "one"), invalid])
        except TypeError as error:
            assert "index 1" in str(error), str(error)
        else:
            raise AssertionError(f"Map.Cast accepted an invalid pair {invalid!r}")

    # An invalid name must not resolve to the type preceding an embedded NUL.
    assert not hasattr(ue, "Actor\0suffix")

    def failing_lookup(name: str) -> None:
        raise RuntimeError(name)

    ue.__getattr__ = failing_lookup
    try:
        ue.MissingTypeForLookupTest
    except RuntimeError as error:
        assert error.args == ("MissingTypeForLookupTest",)
    else:
        raise AssertionError("ue swallowed the module hook error")
    finally:
        del ue.__getattr__

    _passed = True


def on_shutdown() -> None:
    if _passed:
        ue.Log("UPY_GENPY_PASS")
