"""Real-engine P0 regression tests for UnrealPython.

Each test case verifies a confirmed P0 audit fix inside a live UE 5.9 runtime.
"""

from __future__ import annotations

import gc
import traceback
from pathlib import Path
from typing import Callable

import ue

_RAN = False
_SHUTDOWN_CONTAINERS: list[object] = []


def _work_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def test_bug02_tupyptr_reentrant_dealloc() -> None:
    """BUG-02: Re-entering UUPyCallableForDelegate::Deinit from __del__ must not double-Py_DECREF."""
    test_obj: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    reentry_count = 0

    class ReentrantSingleCallback:
        def __init__(self, target: ue.UPyTestObject) -> None:
            self.target: ue.UPyTestObject = target
            self.entered: bool = False

        def __call__(self, value: int) -> int:
            return value + 10

        def __del__(self) -> None:
            nonlocal reentry_count
            if not self.entered:
                self.entered = True
                reentry_count += 1
                self.target.Delegate.Unbind()

    cb = ReentrantSingleCallback(test_obj)
    test_obj.Delegate.Bind(cb)
    assert test_obj.Delegate.Execute(5) == 15
    del cb
    test_obj.Delegate.Unbind()
    gc.collect()
    assert reentry_count == 1
    assert not test_obj.Delegate.IsBound()

    multi_reentry_count = 0

    class ReentrantMultiCallback:
        def __init__(self, target: ue.UPyTestObject) -> None:
            self.target: ue.UPyTestObject = target
            self.entered: bool = False

        def __call__(self, text: str) -> None:
            pass

        def __del__(self) -> None:
            nonlocal multi_reentry_count
            if not self.entered:
                self.entered = True
                multi_reentry_count += 1
                self.target.MulticastDelegate.Clear()

    mcb = ReentrantMultiCallback(test_obj)
    test_obj.MulticastDelegate.Add(mcb)
    del mcb
    test_obj.MulticastDelegate.Clear()
    gc.collect()
    assert multi_reentry_count == 1


def test_bug01_parallel_gc_no_gil_deadlock() -> None:
    """BUG-01: Parallel GC must not deadlock when triggered while GameThread holds GIL, and must keep refs alive."""
    ue.KismetSystemLibrary.ExecuteConsoleCommand(None, "gc.AllowParallelGC 1", None)

    kept_in_array: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    kept_in_array.Int = 111
    arr: ue.Array = ue.Array(ue.UPyTestObject)
    arr.Append(kept_in_array)

    kept_in_map: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    kept_in_map.Int = 222
    mapping: ue.Map = ue.Map(str, ue.UPyTestObject)
    mapping["k"] = kept_in_map

    kept_in_set: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    kept_in_set.Int = 333
    obj_set: ue.Set = ue.Set(ue.UPyTestObject)
    obj_set.Add(kept_in_set)

    # Also keep standalone structs active in FUPyReferenceCollector
    structs: list[ue.HitResult] = [ue.HitResult() for _ in range(16)]

    # Drop Python locals holding the UObjects; only the standalone containers keep them alive for UE GC
    del kept_in_array, kept_in_map, kept_in_set

    # Trigger parallel GC repeatedly while GameThread holds GIL (AutoGen KismetSystemLibrary.CollectGarbage)
    for _ in range(10):
        ue.KismetSystemLibrary.CollectGarbage()
        ue.CollectGarbage()

    assert len(arr) == 1 and arr[0].Int == 111
    assert mapping["k"].Int == 222
    recovered = list(obj_set)
    assert len(recovered) == 1 and recovered[0].Int == 333
    assert len(structs) == 16


def test_bug03_notify_uobject_deleted_invalidates_struct_ref() -> None:
    """BUG-03: Deleting a UObject must invalidate borrowed struct wrappers instead of copying destructed memory."""
    @ue.ustruct()
    class Bug03PayloadStruct(ue.StructBase):
        Label = ue.uproperty(str)
        Target = ue.uproperty(ue.Object)

    @ue.uclass()
    class Bug03OwnerObject(ue.Object):
        Payload = ue.uproperty(Bug03PayloadStruct)

    owner = ue.NewObject(Bug03OwnerObject)
    target: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    owner.Payload.Label = "heap_string_" * 64
    owner.Payload.Target = target

    # Keep borrowed reference wrapper while dropping owner and target so both become unreachable in same GC
    borrowed = owner.Payload
    assert borrowed.Label.startswith("heap_string_")
    del owner, target

    # First GC destroys non-native Payload and frees target; second GC verifies no dangling UObject* was resurrected
    ue.CollectGarbage()
    ue.CollectGarbage()

    try:
        _ = borrowed.Label
    except Exception:
        pass
    else:
        raise AssertionError("Borrowed struct wrapper should have been invalidated when owner was GC'd")


def test_bug04_struct_deinit_after_struct_redefinition() -> None:
    """BUG-04: Destroying struct wrapper instances after dynamic struct redefinition/GC must not crash."""
    @ue.ustruct()
    class Bug04DynamicStruct(ue.StructBase):
        Value = ue.uproperty(int)

    inst = Bug04DynamicStruct()
    inst.Value = 42
    assert inst.Value == 42

    # Redefine the struct type with the same name so the previous UUPyGeneratedStruct is replaced & GC'd
    @ue.ustruct()
    class Bug04DynamicStruct(ue.StructBase):  # type: ignore[no-redef]
        Value = ue.uproperty(int)
        Extra = ue.uproperty(str)

    ue.CollectGarbage()
    # Explicitly destroy old instance and trigger GC to exercise FUPyWrapperStruct::Deinit + AllocPolicy
    del inst
    gc.collect()
    ue.CollectGarbage()

    new_inst = Bug04DynamicStruct()
    new_inst.Value = 99
    new_inst.Extra = "ok"
    assert new_inst.Value == 99 and new_inst.Extra == "ok"


def test_bug05_instanced_struct_custom_aro() -> None:
    """BUG-05: Standalone FInstancedStruct held in Python must keep referenced UObjects alive across GC."""
    target: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    target.Int = 777
    inst_struct = ue.UPyTestObject.MakeInstancedStructWithObject(target)
    del target

    ue.CollectGarbage()
    ue.CollectGarbage()

    recovered: ue.UPyTestObject = ue.UPyTestObject.GetObjectFromInstancedStruct(inst_struct)
    assert recovered is not None, "FInstancedStruct inner UObject was prematurely garbage collected"
    assert recovered.Int == 777


def test_bug06_shutdown_containers_pre_exit() -> None:
    """BUG-06: Keep standalone containers alive until Py_Finalize() and verify on_shutdown runs before GExitPurge."""
    arr: ue.Array = ue.Array(ue.UPyTestStruct)
    arr.Append(ue.UPyTestStruct())
    s: ue.Set = ue.Set(ue.UPyTestStruct)
    s.Add(ue.UPyTestStruct())
    m: ue.Map = ue.Map(int, ue.UPyTestStruct)
    m[1] = ue.UPyTestStruct()
    _SHUTDOWN_CONTAINERS.extend([arr, s, m])


def test_bug11_fixed_array_in_container() -> None:
    """BUG-11: Fixed-array UPROPERTY read/write/equality via InContainer & Reference wrapper."""
    obj: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    arr = obj.FixedIntArray
    assert len(arr) == 3
    assert list(arr) == [1, 2, 3]
    assert arr == [1, 2, 3]
    obj.FixedIntArray = [10, 20, 30]
    assert list(obj.FixedIntArray) == [10, 20, 30]
    assert obj.FixedIntArray == [10, 20, 30]
    assert obj.FixedIntArray != [10, 20, 31]


def test_bug12_fixed_array_empty_sequence() -> None:
    """BUG-12: Empty sequence cast/assign/compare/concat on FixedArray must not hit check(InArrayDim > 0)."""
    obj: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    arr = obj.FixedIntArray
    assert (arr == []) is False
    assert (arr != []) is True
    try:
        obj.FixedIntArray = []
    except (TypeError, ValueError):
        pass
    else:
        raise AssertionError("Assigning [] to FixedArray should have raised an error")
    try:
        _ = arr + []
    except (TypeError, ValueError):
        pass
    else:
        raise AssertionError("Concatenating [] with FixedArray should have raised an error")


def test_bug13_unhashable_map_and_set_keys() -> None:
    """BUG-13: Unhashable Map keys and Set elements must raise TypeError cleanly before allocating/mutating state."""
    for bad_type in (ue.HitResult, ue.Rotator):
        try:
            _ = ue.Map(bad_type, int)
        except TypeError:
            pass
        else:
            raise AssertionError(f"ue.Map({bad_type}, int) should have raised TypeError")

        try:
            _ = ue.Set(bad_type)
        except TypeError:
            pass
        else:
            raise AssertionError(f"ue.Set({bad_type}) should have raised TypeError")

    try:
        _ = ue.Map.FromKeys([ue.HitResult()], 1)
    except TypeError:
        pass
    else:
        raise AssertionError("ue.Map.FromKeys([HitResult()], 1) should have raised TypeError")

    # Failed Set.__init__ must not leave SetProp/SetInstance initialized
    raw_set = ue.Set.__new__(ue.Set)
    try:
        raw_set.__init__(ue.HitResult)
    except TypeError:
        pass
    else:
        raise AssertionError("Set.__init__(HitResult) should have raised TypeError")
    try:
        raw_set.Add(ue.HitResult())
    except Exception:
        pass
    else:
        raise AssertionError("Failed Set.__init__ left wrapper usable instead of uninitialized")


def test_bug14_delegates_copy_struct_sparse_and_equality() -> None:
    """BUG-14: Delegate Copy/Steal, standalone struct persistence, sparse delegate assignment/cache/remove, closure equality."""
    # 1. Delegate returned by value (Copy/Steal) must not hit checkf(0)
    owner: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    owner.Delegate.Bind(lambda v: v * 3)
    copied_del = owner.ReturnDelegateCopy()
    assert copied_del.IsBound()
    assert copied_del.Execute(7) == 21
    ue.CollectGarbage()
    assert copied_del.Execute(8) == 24

    # 2. Standalone struct delegate must NOT unbind when temporary wrapper dies at statement end
    holder = ue.UPyTestDelegateStruct()
    called_msgs: list[str] = []
    holder.Delegate.Bind(lambda v: v + 100)
    holder.MulticastDelegate.Add(lambda s: called_msgs.append(s))
    gc.collect()
    ue.CollectGarbage()
    assert holder.Delegate.IsBound(), "Standalone struct delegate unbound on wrapper dealloc!"
    assert holder.Delegate.Execute(5) == 105
    assert holder.MulticastDelegate.IsBound(), "Standalone struct multicast delegate lost binding!"
    holder.MulticastDelegate.Broadcast("hello_struct")
    assert called_msgs == ["hello_struct"]

    # 3. Distinct dynamic methods (UPyCFunctionWithClosureObject) on the same object must not compare equal
    owner2: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    owner2.MulticastDelegate.Clear()
    owner2.MulticastDelegate.AddUnique(owner2.MulticastDelegatePropertyCallback)
    owner2.MulticastDelegate.AddUnique(owner2.CheckBoolParam)
    assert owner2.MulticastDelegate.Contains(owner2.MulticastDelegatePropertyCallback)
    assert owner2.MulticastDelegate.Contains(owner2.CheckBoolParam)
    owner2.MulticastDelegate.Remove(owner2.CheckBoolParam)
    assert owner2.MulticastDelegate.Contains(owner2.MulticastDelegatePropertyCallback)
    assert not owner2.MulticastDelegate.Contains(owner2.CheckBoolParam)

    # 4. Sparse multicast delegate: cached wrapper (no leak), safe assignment (unbound & bound), clean Remove
    comp1: ue.BoxComponent = ue.NewObject(ue.BoxComponent)
    comp2: ue.BoxComponent = ue.NewObject(ue.BoxComponent)
    assert comp1.OnComponentBeginOverlap is comp1.OnComponentBeginOverlap
    # Assign unbound sparse delegate (DelegateInstance is nullptr) must not crash
    comp2.OnComponentBeginOverlap = comp1.OnComponentBeginOverlap
    assert not comp2.OnComponentBeginOverlap.IsBound()
    sparse_cb = lambda *args: None
    comp1.OnComponentBeginOverlap.Add(sparse_cb)
    assert comp1.OnComponentBeginOverlap.IsBound()
    comp2.OnComponentBeginOverlap = comp1.OnComponentBeginOverlap
    assert comp2.OnComponentBeginOverlap.IsBound()
    comp1.OnComponentBeginOverlap.Remove(sparse_cb)
    assert not comp1.OnComponentBeginOverlap.IsBound()
    comp2.OnComponentBeginOverlap.Clear()
    assert not comp2.OnComponentBeginOverlap.IsBound()


def test_bug15_none_class_reflection_and_iterators() -> None:
    """BUG-15: Passing None to reflection query functions or ClassIterator/StructIterator must raise TypeError."""
    calls: list[tuple[str, Callable[[], object]]] = [
        ("GetFunctionFlags", lambda: ue.GetFunctionFlags(None, "Foo")),
        ("GetClassFlags", lambda: ue.GetClassFlags(None)),
        ("GetPropertyFlags", lambda: ue.GetPropertyFlags(None, "Foo")),
        ("GetPropertyRepNotifyName", lambda: ue.GetPropertyRepNotifyName(None, "Foo")),
        ("GetPropertyReplicationInfo", lambda: ue.GetPropertyReplicationInfo(None, "Foo")),
        ("GetPropertyLifetimeReplicationInfo", lambda: ue.GetPropertyLifetimeReplicationInfo(None, "Foo")),
        ("GetTypeFromClass", lambda: ue.GetTypeFromClass(None)),
        ("GetTypeFromStruct", lambda: ue.GetTypeFromStruct(None)),
        ("ClassIterator", lambda: ue.ClassIterator(None)),
        ("StructIterator", lambda: ue.StructIterator(None)),
    ]
    for label, call in calls:
        try:
            call()
        except TypeError:
            pass
        else:
            raise AssertionError(f"ue.{label}(None) should have raised TypeError")


def test_bug16_rename_and_new_object_safety() -> None:
    """BUG-16: Rename collision, NewObject class collision, top-level Package Outer=None, and Actor guard."""
    obj1: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject, Name="Bug16ObjA")
    obj2: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject, Name="Bug16ObjB")
    # 1. Renaming onto an existing name in the same outer must raise RuntimeError instead of UE Fatal
    try:
        obj2.Rename("Bug16ObjA")
    except RuntimeError:
        pass
    else:
        raise AssertionError("Rename onto colliding object name should have raised RuntimeError")

    # 2. Creating a different-class object with the same name must raise RuntimeError instead of UE Fatal
    try:
        _ = ue.NewObject(ue.BoxComponent, Name="Bug16ObjA")
    except RuntimeError:
        pass
    else:
        raise AssertionError("NewObject same-name different-class should have raised RuntimeError")

    # 3. Creating a top-level UPackage with Outer=None must succeed with null outer
    pkg: ue.Package = ue.NewObject(ue.Package, None, "/Temp/Bug16TopLevelPkg")
    assert pkg is not None
    assert pkg.GetOuter() is None

    # 4. Creating an AActor subclass via NewObject must raise TypeError
    try:
        _ = ue.NewObject(ue.Actor)
    except TypeError:
        pass
    else:
        raise AssertionError("NewObject(ue.Actor) should have raised TypeError")

    assert obj1.GetName() == "Bug16ObjA"


def test_bug17_standalone_struct_reinit_invalidates_children() -> None:
    """BUG-17: Re-calling __init__ on a standalone heap struct must invalidate child Reference wrappers."""
    hit = ue.HitResult()
    normal_ref = hit.Normal
    normal_ref.X = 3.0
    assert hit.Normal.X == 3.0
    hit.__init__()
    try:
        _ = normal_ref.X
    except Exception:
        pass
    else:
        raise AssertionError("Child struct Reference wrapper survived parent HitResult.__init__() (Heap UAF)")

    st = ue.UPyTestStruct()
    inner_ref = st.InnerStruct
    arr_ref = st.StringArray
    inner_ref.IntValue = 77
    arr_ref.Append("abc")
    assert st.InnerStruct.IntValue == 77
    assert len(st.StringArray) == 1
    st.__init__()
    for label, fn in (("inner_ref.IntValue", lambda: inner_ref.IntValue), ("len(arr_ref)", lambda: len(arr_ref))):
        try:
            fn()
        except Exception:
            pass
        else:
            raise AssertionError(f"Child wrapper {label} survived parent UPyTestStruct.__init__()")


def test_bug26_generated_class_get_authoritative_class() -> None:
    """BUG-26: UUPyGeneratedClass::GetAuthoritativeClass must return itself instead of UE Fatal in WITH_EDITOR."""
    @ue.uclass(Blueprintable=True)
    class Bug26AuthoritativeClass(ue.Object):
        Value = ue.uproperty(int)

    cls: ue.Class = Bug26AuthoritativeClass.StaticClass()
    auth: ue.Class = ue.UPyTestObject.TestGetAuthoritativeClass(cls)
    assert auth == cls


def test_bug27_property_def_equality() -> None:
    """BUG-27: UPyUtil::FPropertyDef::operator== must compare nested KeyDef/ValueDef and never deref null."""
    assert ue.UPyTestObject.TestPropertyDefEquality() is True


def test_bug28_generated_struct() -> None:
    """BUG-28: UUPyGeneratedStruct native super ctor/dtor, GetStructTypeHash, alignment, and _post_init wrapper invalidation."""
    escaped: list[object] = []

    @ue.ustruct()
    class PyBug28VirtualDerivedStruct(ue.UPyTestNativeBaseStruct):
        ExtraInt = ue.uproperty(int)
        ExtraName = ue.uproperty(str)

        def _post_init(self) -> None:
            self.ExtraInt = 88
            self.ExtraName = "ready"
            escaped.append(self)

    # 1) Native base vtable construction, alignment, GetStructTypeHash, and native destructor
    script_struct: ue.ScriptStruct = PyBug28VirtualDerivedStruct.StaticStruct()
    assert ue.UPyTestObject.TestGeneratedStructVirtualBase(script_struct) is True
    assert len(escaped) == 1

    # Escaped temporary wrapper from _post_init must have been invalidated on return
    escaped_ref = escaped[0]
    escaped_raised = False
    try:
        _ = escaped_ref.ExtraInt
    except Exception:
        escaped_raised = True
    assert escaped_raised, "escaped _post_init self wrapper was not invalidated"

    # 2) Creating instance in Python allocates with 16-byte alignment and preserves BaseToken + _post_init values
    inst = PyBug28VirtualDerivedStruct()
    assert inst.BaseToken == 0x12345678
    assert inst.ExtraInt == 88
    assert inst.ExtraName == "ready"
    assert len(escaped) == 2
    escaped_ref2 = escaped[1]
    escaped_raised2 = False
    try:
        _ = escaped_ref2.ExtraName
    except Exception:
        escaped_raised2 = True
    assert escaped_raised2, "second escaped _post_init self wrapper was not invalidated"

    # 3) Hashing generated structs inside ue.Set and ue.Map (must not crash on null CppStructOps)
    @ue.ustruct()
    class PyBug28HashableKey(ue.StructBase):
        KeyId = ue.uproperty(int)
        Tag = ue.uproperty(str)

    k1 = PyBug28HashableKey()
    k1.KeyId = 10
    k1.Tag = "alpha"
    k2 = PyBug28HashableKey()
    k2.KeyId = 10
    k2.Tag = "alpha"
    k3 = PyBug28HashableKey()
    k3.KeyId = 20
    k3.Tag = "beta"

    s = ue.Set(PyBug28HashableKey)
    s.Add(k1)
    assert k2 in s
    assert k3 not in s

    m = ue.Map(PyBug28HashableKey, int)
    m[k1] = 123
    assert m[k2] == 123
    assert k3 not in m

    # 4) Aligned stack allocation in InvokePythonCallableFromUnrealFunctionThunk (16-byte FTransform param)
    @ue.uclass()
    class PyBug28AlignedFuncHost(ue.Object):
        @ue.ufunction(Params=[ue.Transform], Ret=ue.Transform)
        def EchoTransform(self, InTransform: ue.Transform) -> ue.Transform:
            return InTransform

    host: ue.Object = ue.NewObject(PyBug28AlignedFuncHost)
    tf: ue.Transform = ue.Transform()
    tf.SetLocation(ue.Vector(1.0, 2.0, 3.0))
    out_tf: ue.Transform = host.EchoTransform(tf)
    out_loc: ue.Vector = out_tf.GetLocation()
    assert out_loc.X == 1.0 and out_loc.Y == 2.0 and out_loc.Z == 3.0


def test_bug29_descriptor_uaf_and_reparent() -> None:
    """BUG-29: Retire descriptors safely on type destruction and preserve Children/dedup props/flags+meta in ReparentClass."""
    # 1) Descriptor retirement on redefined UUPyGeneratedClass
    @ue.uclass()
    class PyBug29RetireCls(ue.Object):
        Val = ue.uproperty(int)

        @ue.ufunction(Ret=int)
        def GetVal(self) -> int:
            return self.Val

    old_cls = PyBug29RetireCls
    old_prop_desc = old_cls.__dict__["Val"]
    old_fn_desc = old_cls.__dict__["GetVal"]
    old_obj: ue.Object = ue.NewObject(old_cls)
    old_obj.Val = 9
    assert old_obj.GetVal() == 9
    bound_fn = old_obj.GetVal
    # Keep a live object of old_cls only via bound_fn.__self__? No, let old_obj & OldClass be GC'd
    del old_obj

    @ue.uclass()
    class PyBug29RetireCls(ue.Object):  # noqa: F811
        Val = ue.uproperty(int)

    ue.CollectGarbage()
    ue.CollectGarbage()

    assert "Val" not in old_cls.__dict__, "retired property descriptor should be removed from old class dict"
    assert "GetVal" not in old_cls.__dict__, "retired method descriptor should be removed from old class dict"
    assert "GetVal" in str(bound_fn)
    assert bound_fn.__name__ == "GetVal"
    bound_raised = False
    try:
        bound_fn()
    except Exception:
        bound_raised = True
    assert bound_raised, "calling retired bound method must raise cleanly"

    # Also test retired struct descriptor
    @ue.ustruct()
    class PyBug29RetireStruct(ue.StructBase):
        Num = ue.uproperty(int)

    old_s_cls = PyBug29RetireStruct
    old_s_desc = old_s_cls.__dict__["Num"]
    old_s_inst = old_s_cls()
    old_s_inst.Num = 7
    assert old_s_inst.Num == 7
    del old_s_inst

    @ue.ustruct()
    class PyBug29RetireStruct(ue.StructBase):  # noqa: F811
        Num = ue.uproperty(int)

    ue.CollectGarbage()
    ue.CollectGarbage()

    assert "Num" not in old_s_cls.__dict__, "retired struct property descriptor should be removed from old struct dict"
    old_s_shell = old_s_cls.__new__(old_s_cls)
    struct_desc_raised = False
    try:
        _ = old_s_desc.__get__(old_s_shell, old_s_cls)
    except Exception:
        struct_desc_raised = True
    assert struct_desc_raised, "reading retired struct descriptor must raise cleanly"

    # 2) ReparentClass: Children linking, Getter/Setter single FProperty, CLASS_Abstract & MetaData preservation
    @ue.uclass()
    class PyBug29Parent(ue.Object):
        BaseVal = ue.uproperty(int)

    @ue.uclass(Abstract=True, Meta={"CustomBug29Tag": "KeptAfterReparent"})
    class PyBug29AbstractChild(PyBug29Parent):
        @ue.ufunction(Getter=True, Pure=True, Ret=int)
        def GetScore(self) -> int:
            return self._Score

        @ue.ufunction(Setter=True, Params=[int])
        def SetScore(self, InVal: int) -> None:
            self._Score = InVal

        Score = ue.uproperty(int, Getter="GetScore", Setter="SetScore")

        @ue.ufunction(Ret=int)
        def Compute(self) -> int:
            return self._Score + 1

    @ue.uclass()
    class PyBug29ConcreteChild(PyBug29Parent):
        @ue.ufunction(Getter=True, Pure=True, Ret=int)
        def GetScore(self) -> int:
            return self._Score

        @ue.ufunction(Setter=True, Params=[int])
        def SetScore(self, InVal: int) -> None:
            self._Score = InVal

        Score = ue.uproperty(int, Getter="GetScore", Setter="SetScore")

        @ue.ufunction(Ret=int)
        def Compute(self) -> int:
            return self._Score + 1

    # Redefine parent to trigger ReparentDerivedClasses -> ReparentClass on both children
    @ue.uclass()
    class PyBug29Parent(ue.Object):  # noqa: F811
        BaseVal = ue.uproperty(int)
        BaseVal2 = ue.uproperty(int)

    ue.CollectGarbage()
    ue.CollectGarbage()

    abs_cls: ue.Class = PyBug29AbstractChild.StaticClass()
    conc_cls: ue.Class = PyBug29ConcreteChild.StaticClass()
    assert ue.UPyTestObject.TestReparentedClassIntegrity(abs_cls, "Compute", "Score", "CustomBug29Tag", "KeptAfterReparent", True) is True
    assert ue.UPyTestObject.TestReparentedClassIntegrity(conc_cls, "Compute", "Score", "", "", False) is True

    child_obj: ue.Object = ue.NewObject(PyBug29ConcreteChild)
    child_obj.Score = 55
    assert child_obj._Score == 55, "Getter/Setter property and backing _Score must share a single FProperty after ReparentClass"
    assert child_obj.Score == 55
    assert child_obj.Compute() == 56


def test_bug38_del_autogen_property() -> None:
    """BUG-38: del on AutoGen struct/class properties and UFunction setter properties must raise TypeError cleanly."""
    v: ue.Vector = ue.Vector(1.0, 2.0, 3.0)
    struct_del_raised = False
    try:
        del v.X
    except TypeError:
        struct_del_raised = True
    assert struct_del_raised and v.X == 1.0

    comp: ue.ParticleSystemComponent = ue.NewObject(ue.ParticleSystemComponent)
    comp.CustomTimeDilation = 2.5
    class_del_raised = False
    try:
        del comp.CustomTimeDilation
    except TypeError:
        class_del_raised = True
    assert class_del_raised and comp.CustomTimeDilation == 2.5

    setter_calls: list[int] = []

    @ue.uclass()
    class PyBug38SetterHost(ue.Object):
        @ue.ufunction(Setter=True, Params=[int])
        def SetValue(self, InVal: int) -> None:
            setter_calls.append(InVal)
            self._Value = InVal

        Value = ue.uproperty(int, Setter="SetValue")

    host: ue.Object = ue.NewObject(PyBug38SetterHost)
    host.Value = 42
    assert setter_calls == [42] and host._Value == 42
    setter_del_raised = False
    try:
        del host.Value
    except TypeError:
        setter_del_raised = True
    assert setter_del_raised
    assert setter_calls == [42] and host._Value == 42, "del must not call setter UFunction with zeroed default arg"


def test_bug39_autogen_enum_containers() -> None:
    """BUG-39: AutoGen TMap/TArray/TSet with enum / TEnumAsByte elements must convert via NativizeEnumEntry/PythonizeEnumEntry."""
    # 1) TMap<EPerQualityLevels, int32> round-trip on StaticMesh (AutoGen)
    mesh: ue.StaticMesh = ue.NewObject(ue.StaticMesh)
    mesh.SetMinLODForQualityLevels({ue.EPerQualityLevels.Low: 1, ue.EPerQualityLevels.High: 0}, 0)
    quality_map, default_lod = mesh.GetMinLODForQualityLevels()
    assert isinstance(quality_map, dict)
    assert quality_map.get(ue.EPerQualityLevels.Low) == 1
    assert quality_map.get(ue.EPerQualityLevels.High) == 0
    assert default_lod == 0

    # 2) TArray<TEnumAsByte<EObjectTypeQuery>> argument on KismetSystemLibrary.BoxOverlapActors (AutoGen)
    overlapped, actors = ue.KismetSystemLibrary.BoxOverlapActors(
        None,
        ue.Vector(0.0, 0.0, 0.0),
        ue.Vector(10.0, 10.0, 10.0),
        [ue.EObjectTypeQuery.ObjectTypeQuery1],
        None,
        [],
    )
    assert isinstance(overlapped, bool)
    assert isinstance(actors, list)


def test_bug40_uninitialized_autogen_struct() -> None:
    """BUG-40: Uninitialized AutoGen structs via __new__ must raise cleanly across operators, RichCmp, and NativizeStructInstance."""
    uninit_vec = ue.Vector.__new__(ue.Vector)
    valid_vec: ue.Vector = ue.Vector(1.0, 2.0, 3.0)

    def assert_raises(fn: Callable[[], object], label: str) -> None:
        raised = False
        try:
            fn()
        except Exception:
            raised = True
        assert raised, f"expected exception for {label}"

    assert_raises(lambda: uninit_vec + valid_vec, "uninit + valid")
    assert_raises(lambda: valid_vec + uninit_vec, "valid + uninit")
    assert_raises(lambda: -uninit_vec, "-uninit")
    assert_raises(lambda: uninit_vec == valid_vec, "uninit == valid")
    assert_raises(lambda: valid_vec == uninit_vec, "valid == uninit")
    assert_raises(lambda: ue.Vector.Dist(uninit_vec, valid_vec), "Dist(uninit, valid)")
    assert_raises(lambda: uninit_vec.X, "uninit.X")

    uninit_hit = ue.HitResult.__new__(ue.HitResult)
    valid_hit: ue.HitResult = ue.HitResult()
    assert_raises(lambda: uninit_hit == valid_hit, "uninit_hit == valid_hit")
    assert_raises(lambda: uninit_hit.bBlockingHit, "uninit_hit.bBlockingHit")


def test_bug41_autogen_force_reflection_safety() -> None:
    empty_class_path: ue.SoftClassPath = ue.SoftClassPath()
    resolved_cls = ue.KismetSystemLibrary.GetClassFromSoftPath(empty_class_path)
    assert resolved_cls is None, f"expected None for empty SoftClassPath, got {resolved_cls}"

    empty_obj_path: ue.SoftObjectPath = ue.SoftObjectPath()
    resolved_obj = ue.KismetSystemLibrary.GetObjectFromSoftPath(empty_obj_path)
    assert resolved_obj is None, f"expected None for empty SoftObjectPath, got {resolved_obj}"

    list_view: ue.ListView = ue.NewObject(ue.ListView)
    assert list_view.BP_GetNumItemsSelected() == 0
    assert list_view.BP_GetSelectedItem() is None
    probe_item: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    assert list_view.BP_IsItemVisible(probe_item) is False

    tex: ue.Texture2D = ue.NewObject(ue.Texture2D)
    size_x: int = tex.Blueprint_GetSizeX()
    size_y: int = tex.Blueprint_GetSizeY()
    assert isinstance(size_x, int) and size_x >= 0, f"unexpected Blueprint_GetSizeX: {size_x}"
    assert isinstance(size_y, int) and size_y >= 0, f"unexpected Blueprint_GetSizeY: {size_y}"

    list_view.BP_SetItemSelection(probe_item, True)
    list_view.BP_ClearSelection()
    assert list_view.BP_GetNumItemsSelected() == 0


TESTS: list[tuple[str, Callable[[], None]]] = [
    ("BUG-01_parallel_gc_no_gil_deadlock", test_bug01_parallel_gc_no_gil_deadlock),
    ("BUG-02_tupyptr_reentrant_dealloc", test_bug02_tupyptr_reentrant_dealloc),
    ("BUG-03_notify_uobject_deleted_invalidates_struct_ref", test_bug03_notify_uobject_deleted_invalidates_struct_ref),
    ("BUG-04_struct_deinit_after_struct_redefinition", test_bug04_struct_deinit_after_struct_redefinition),
    ("BUG-05_instanced_struct_custom_aro", test_bug05_instanced_struct_custom_aro),
    ("BUG-06_shutdown_containers_pre_exit", test_bug06_shutdown_containers_pre_exit),
    ("BUG-11_fixed_array_in_container", test_bug11_fixed_array_in_container),
    ("BUG-12_fixed_array_empty_sequence", test_bug12_fixed_array_empty_sequence),
    ("BUG-13_unhashable_map_and_set_keys", test_bug13_unhashable_map_and_set_keys),
    ("BUG-14_delegates_copy_struct_sparse_and_equality", test_bug14_delegates_copy_struct_sparse_and_equality),
    ("BUG-15_none_class_reflection_and_iterators", test_bug15_none_class_reflection_and_iterators),
    ("BUG-16_rename_and_new_object_safety", test_bug16_rename_and_new_object_safety),
    ("BUG-17_standalone_struct_reinit_invalidates_children", test_bug17_standalone_struct_reinit_invalidates_children),
    ("BUG-26_generated_class_get_authoritative_class", test_bug26_generated_class_get_authoritative_class),
    ("BUG-27_property_def_equality", test_bug27_property_def_equality),
    ("BUG-28_generated_struct", test_bug28_generated_struct),
    ("BUG-29_descriptor_uaf_and_reparent", test_bug29_descriptor_uaf_and_reparent),
    ("BUG-38_del_autogen_property", test_bug38_del_autogen_property),
    ("BUG-39_autogen_enum_containers", test_bug39_autogen_enum_containers),
    ("BUG-40_uninitialized_autogen_struct", test_bug40_uninitialized_autogen_struct),
    ("BUG-41_autogen_force_reflection_safety", test_bug41_autogen_force_reflection_safety),
]


def on_init() -> None:
    global _RAN
    _RAN = False
    _SHUTDOWN_CONTAINERS.clear()


def on_tick() -> None:
    global _RAN
    if _RAN:
        return
    _RAN = True

    work_dir = _work_dir()
    filter_file = work_dir / "filter.txt"
    name_filter = filter_file.read_text(encoding="utf-8").strip() if filter_file.is_file() else ""

    lines: list[str] = []
    failures = 0
    for name, func in TESTS:
        if name_filter and name_filter not in name:
            continue
        try:
            func()
            lines.append(f"PASS {name}")
            ue.Log(f"[P0Test] PASS {name}")
        except BaseException:
            failures += 1
            tb = traceback.format_exc()
            lines.append(f"FAIL {name}\n{tb}")
            ue.LogError(f"[P0Test] FAIL {name}\n{tb}")

    lines.append(f"DONE failures={failures}")
    (work_dir / "result.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    ue.KismetSystemLibrary.ExecuteConsoleCommand(None, "quit", None)


def on_shutdown() -> None:
    # Verify on_shutdown runs before GExitPurge (NewObject is valid during OnPreExit, fails during PurgeAllUObjectsOnExit).
    probe: ue.UPyTestObject = ue.NewObject(ue.UPyTestObject)
    probe.Int = 606
    assert probe.Int == 606
    (_work_dir() / "shutdown_ok.txt").write_text("SHUTDOWN_OK\n", encoding="utf-8")
    ue.Log("[P0Test] on_shutdown complete before exit purge")
