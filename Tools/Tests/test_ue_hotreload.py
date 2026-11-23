"""Unit tests for the UnrealPython hot reload module (Content/Python/ue_hotreload.py).

The reloader is pure Python, so these tests run on a stock CPython without the
engine. A minimal fake ``ue`` module stands in for the native one; its
``uclass``/``ustruct``/``uenum`` decorators mimic how UnrealPython keeps the
previous type when a hot reload re-creates it with the same definition, rejects
a type that a reload adds with the name of an existing type, and discards the
types added by a reload that did not apply.

    python -m unittest discover -s Plugins/UnrealPython/Tools/Tests -p "test_ue_hotreload.py"
"""

from __future__ import annotations

import dataclasses
import gc
import importlib
import inspect
import os
import shutil
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from typing import Any, Callable


PLUGIN_PYTHON_DIR = Path(__file__).resolve().parents[2] / "Content" / "Python"


class _FakeWrapperBase:
    pass


class _FakeEnumBase(int):
    pass


class _FakeDefinition:
    def __init__(self, value: Any) -> None:
        self.value = value

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.value == self.value


class _FakeValueDef(_FakeDefinition):
    pass


class _FakePropertyDef(_FakeDefinition):
    pass


class _FakeFunctionDef(_FakeDefinition):
    def __eq__(self, other: object) -> bool:
        # The declaration, not the Python function behind it, is part of the definition.
        return type(other) is type(self) and other.value.__name__ == self.value.__name__


class _FakeUFunction:
    """Stands in for the method descriptor that calls the Python function behind a UFunction."""

    def __init__(self, function: Callable[..., Any]) -> None:
        self.function = function

    def __get__(self, instance: object, owner: type) -> Callable[..., Any]:
        return self.function if instance is None else types.MethodType(self.function, instance)


def _definition(cls: type) -> dict[str, _FakeDefinition]:
    return {key: value for key, value in cls.__dict__.items() if isinstance(value, _FakeDefinition)}


# Generated types by name, like the Unreal types that UnrealPython finds by name
_fake_types: dict[str, type] = {}
# Types generated for a hot reload that added them, until the next FlushGeneratedTypeReinstancing
_fake_added_types: list[type] = []


def _reject(cls: type, reason: str) -> None:
    cls.__reload_rejected__ = reason
    raise RuntimeError(f"Cannot hot reload this type: {reason}. Restart to apply the change.")


def _fake_generate(cls: type) -> type:
    """Keep the previous type when a hot reload re-created it with the same definition, and reject the reload otherwise."""

    definition = _definition(cls)
    created_by_reload = "__reload_previous__" in cls.__dict__
    previous = cls.__dict__.get("__reload_previous__")
    if created_by_reload:
        delattr(cls, "__reload_previous__")
    elif "ue_hotreload" in sys.modules:
        # A type created without a class statement, or by a module that is not reloading: ask the hot reloader.
        found = sys.modules["ue_hotreload"]._find_previous_type(cls)
        created_by_reload = found is not False
        # Ellipsis: a type of another module re-creates the generated type with its name, if any.
        previous = _fake_types.get(cls.__name__) if found is ... else found if created_by_reload else None

    if previous is not None:
        if _fake_types.get(cls.__name__) is not previous or previous.__dict__.get("_fake_definition") != definition:
            _reject(cls, f"the definition of Unreal type '{cls.__name__}' changed")

        cls.__reload_functions__ = tuple(
            (previous.__dict__[name].function, value.value)
            for name, value in definition.items()
            if isinstance(value, _FakeFunctionDef)
        )
        cls.__reload_kept__ = previous
        return previous

    if created_by_reload and cls.__name__ in _fake_types:
        _reject(cls, f"the reload adds the Unreal type '{cls.__name__}', but a generated type with that name already exists")

    cls._fake_definition = definition
    for name, value in definition.items():
        if isinstance(value, _FakeFunctionDef):
            setattr(cls, name, _FakeUFunction(value.value))
    _fake_types[cls.__name__] = cls
    if created_by_reload:
        _fake_added_types.append(cls)
    return cls


def _fake_flush() -> None:
    """Discard the types added by a reload whose module's reload did not apply; keep tracking those still reloading."""

    pending = []
    for cls in _fake_added_types:
        if "__reload_discard__" not in cls.__dict__:
            pending.append(cls)
            continue

        discard = cls.__dict__["__reload_discard__"]
        delattr(cls, "__reload_discard__")
        if discard and _fake_types.get(cls.__name__) is cls:
            del _fake_types[cls.__name__]
    _fake_added_types[:] = pending


def _fake_decorator(*args: Any, **kwargs: Any) -> Callable[[type], type]:
    return _fake_generate


def _fake_ufunction(*args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], _FakeFunctionDef]:
    return _FakeFunctionDef


def _install_fake_ue() -> types.ModuleType:
    fake_ue = types.ModuleType("ue")
    fake_ue.Log = lambda message: None
    fake_ue.LogWarning = lambda message: None
    fake_ue.LogError = lambda message: None
    fake_ue.FlushGeneratedTypeReinstancing = _fake_flush
    fake_ue.WrapperBase = _FakeWrapperBase
    fake_ue.EnumBase = _FakeEnumBase
    fake_ue.ValueDef = _FakeValueDef
    fake_ue.PropertyDef = _FakePropertyDef
    fake_ue.FunctionDef = _FakeFunctionDef
    fake_ue.uclass = _fake_decorator
    fake_ue.ustruct = _fake_decorator
    fake_ue.uenum = _fake_decorator
    fake_ue.uproperty = _FakePropertyDef
    fake_ue.uvalue = _FakeValueDef
    fake_ue.ufunction = _fake_ufunction
    sys.modules["ue"] = fake_ue
    return fake_ue


_original_ue = sys.modules.get("ue")
fake_ue = _install_fake_ue()
sys.path.insert(0, str(PLUGIN_PYTHON_DIR))
import ue_hotreload  # noqa: E402

ue_hotreload.ue = fake_ue


def _tracked_object_count(root: Any) -> int:
    """How many objects that the garbage collector tracks hang on ``root``, itself included; code and definitions aside."""

    seen: set[int] = set()
    pending: list[Any] = [root]
    count = 0
    while pending:
        obj = pending.pop()
        if id(obj) in seen or isinstance(obj, (type, types.ModuleType, types.FunctionType, types.CodeType)):
            continue

        seen.add(id(obj))
        count += gc.is_tracked(obj)
        pending.extend(gc.get_referents(obj))
    return count


class HotReloadTestCase(unittest.TestCase):
    # UnrealPython tracks the source of the project's scripts; UntrackedSourceTests covers modules without it.
    TRACK_SOURCES = True

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="ue_hotreload_test_"))
        self.module_names: list[str] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.logs: list[str] = []
        fake_ue.LogError = self.errors.append
        fake_ue.LogWarning = self.warnings.append
        fake_ue.Log = self.logs.append
        _fake_types.clear()
        _fake_added_types.clear()
        sys.path.insert(0, str(self.root))
        if self.TRACK_SOURCES:
            ue_hotreload.track_sources([str(self.root)])
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        sys.path.remove(str(self.root))
        for name in self.module_names:
            sys.modules.pop(name, None)
            ue_hotreload._source_records.pop(name, None)
            ue_hotreload._stale_modules.pop(name, None)
        ue_hotreload._tracked_directories.clear()
        fake_ue.LogError = lambda message: None
        fake_ue.LogWarning = lambda message: None
        fake_ue.Log = lambda message: None
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, relative_path: str, source: str) -> Path:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source), encoding="utf-8")
        return path

    def load(self, name: str) -> Any:
        self.module_names.append(name)
        importlib.invalidate_caches()
        return importlib.import_module(name)

    def reload_files(self, *paths: Path) -> ue_hotreload.ReloadReport:
        return ue_hotreload.reload_files([str(path) for path in paths])

    def reload_modified(self, *paths: Path) -> ue_hotreload.ReloadReport:
        return ue_hotreload.reload_modified([str(path) for path in paths])


class FunctionReloadTests(HotReloadTestCase):
    def test_previous_function_objects_run_new_code(self) -> None:
        path = self.write("hr_func_a.py", "def value():\n    return 1\n")
        self.write("hr_func_b.py", "from hr_func_a import value\n\ndef call():\n    return value()\n")
        module_a = self.load("hr_func_a")
        module_b = self.load("hr_func_b")
        captured = module_a.value

        self.write("hr_func_a.py", "def value(scale=1):\n    return 2 * scale\n")
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_func_a"])
        self.assertIs(module_a.value, captured)
        self.assertIs(module_b.value, captured)
        self.assertEqual(captured(), 2)
        self.assertEqual(captured(scale=3), 6)
        self.assertEqual(module_b.call(), 2)
        self.assertEqual(report.functions, 1)

    def test_decorated_function_wrapper_calls_new_function(self) -> None:
        source = """
            import functools

            def deco(func):
                @functools.wraps(func)
                def wrapper(*args):
                    return func(*args)
                return wrapper

            @deco
            def value():
                return {result}
        """
        path = self.write("hr_deco.py", source.format(result=1))
        module = self.load("hr_deco")
        captured = module.value

        self.write("hr_deco.py", source.format(result=2))
        self.reload_files(path)

        self.assertIs(module.value, captured)
        self.assertEqual(captured(), 2)

    def test_cached_function_wrapper_keeps_identity_and_runs_new_code(self) -> None:
        source = "import functools\n\n@functools.lru_cache(maxsize=None)\ndef value(key):\n    return key * {factor}\n"
        path = self.write("hr_cached.py", source.format(factor=1))
        module = self.load("hr_cached")
        captured = module.value

        self.write("hr_cached.py", source.format(factor=10))
        self.reload_files(path)

        self.assertIs(module.value, captured)
        self.assertEqual(captured(2), 20)

    def test_cached_results_are_dropped_when_the_function_changes(self) -> None:
        source = "import functools\n\n@functools.lru_cache(maxsize=None)\ndef value(key):\n    return key * {factor}\n"
        path = self.write("hr_cache_hits.py", source.format(factor=2))
        module = self.load("hr_cache_hits")
        self.assertEqual(module.value(3), 6)

        self.write("hr_cache_hits.py", source.format(factor=5))
        self.reload_files(path)

        self.assertEqual(module.value(3), 15)
        self.assertEqual(module.value(4), 20)

    def test_recursive_closure_function_is_updated(self) -> None:
        source = """
            def make():
                def count(n):
                    return {base} if n <= 0 else 1 + count(n - 1)
                return count

            count = make()
        """
        path = self.write("hr_recursive.py", source.format(base=0))
        module = self.load("hr_recursive")
        captured = module.count

        self.write("hr_recursive.py", source.format(base=10))
        report = self.reload_files(path)

        self.assertEqual(report.failed, {})
        self.assertIs(module.count, captured)
        self.assertEqual(captured(2), 12)

    def test_defaults_refer_to_kept_classes_and_enum_members(self) -> None:
        source = """
            import enum

            class Mode(enum.Enum):
                IDLE = 1

            class Item:
                pass

            def pick(mode=Mode.IDLE, cls=Item, *, kind=Item):
                return mode, cls, kind

            def other():
                return {result}
        """
        path = self.write("hr_defaults.py", source.format(result=1))
        module = self.load("hr_defaults")
        mode, item = module.Mode, module.Item

        self.write("hr_defaults.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {})
        self.assertEqual(module.pick(), (mode.IDLE, item, item))
        picked_mode, picked_class, picked_kind = module.pick()
        self.assertIs(picked_mode, mode.IDLE)
        self.assertIs(picked_class, item)
        self.assertIs(picked_kind, item)

    def test_function_whose_closure_variables_changed_keeps_identity(self) -> None:
        source = """
            def make():
                first = 1
                second = 2
                def inner():
                    return {body}
                return inner

            value = make()

            def other():
                return {other}
        """
        path = self.write("hr_closure.py", source.format(body="first", other=1))
        module = self.load("hr_closure")
        captured, other = module.value, module.other

        self.write("hr_closure.py", source.format(body="first + second", other=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_closure"])
        self.assertIs(module.value, captured)
        self.assertIs(module.other, other)
        self.assertEqual((captured(), other()), (3, 2))

        self.write("hr_closure.py", source.format(body="second * 10", other=3))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_closure"])
        self.assertIs(module.value, captured)
        self.assertEqual((captured(), other()), (20, 3))

    def test_name_bound_to_another_definition_is_rebound(self) -> None:
        source = "def fast():\n    return 1\n\ndef slow():\n    return 2\n\nhandler = {target}\n"
        path = self.write("hr_alias.py", source.format(target="fast"))
        module = self.load("hr_alias")
        fast, slow = module.fast, module.slow

        self.write("hr_alias.py", source.format(target="slow"))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {})
        self.assertIs(module.fast, fast)
        self.assertIs(module.slow, slow)
        self.assertIs(module.handler, slow)

    def test_function_that_becomes_a_class_rejects_the_reload(self) -> None:
        path = self.write("hr_kind.py", "def Tool():\n    return 1\n")
        module = self.load("hr_kind")
        tool = module.Tool

        self.write("hr_kind.py", "class Tool:\n    pass\n")
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {"hr_kind": "Tool changed from a function to a class"})
        self.assertIs(module.Tool, tool)


class ClassReloadTests(HotReloadTestCase):
    def test_unchanged_types_keep_identity_when_one_method_changes(self) -> None:
        source = """
            import enum
            from dataclasses import dataclass

            class Mode(enum.Enum):
                IDLE = 1
                RUNNING = 2

            @dataclass(frozen=True)
            class Point:
                x: int
                y: int

            class Helper:
                def help(self):
                    return "help"

            class Service:
                def run(self):
                    return {result}
        """
        path = self.write("hr_identity.py", source.format(result=1))
        module = self.load("hr_identity")
        mode, point, helper, service = module.Mode, module.Point, module.Helper, module.Service
        idle = module.Mode.IDLE
        old_point = module.Point(1, 2)
        old_service = module.Service()

        self.write("hr_identity.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertIs(module.Mode, mode)
        self.assertIs(module.Point, point)
        self.assertIs(module.Helper, helper)
        self.assertIs(module.Service, service)
        self.assertIs(module.Mode.IDLE, idle)
        self.assertIs(module.Mode(1), idle)
        self.assertIsInstance(old_point, module.Point)
        self.assertEqual(old_point, module.Point(1, 2))
        self.assertEqual(old_service.run(), 2)
        self.assertEqual(report.classes, 4)
        self.assertEqual(report.rejected, {})

    def test_existing_instance_and_bound_method_use_reloaded_code(self) -> None:
        source = "class Foo:\n    def value(self):\n        return {result}\n"
        path = self.write("hr_cls.py", source.format(result=1))
        module = self.load("hr_cls")
        old_class = module.Foo
        instance = module.Foo()
        bound = instance.value

        self.write("hr_cls.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertIs(module.Foo, old_class)
        self.assertIs(type(instance), old_class)
        self.assertEqual(instance.value(), 2)
        self.assertEqual(bound(), 2)
        self.assertEqual((report.instances, report.rebound), (0, 0))

    def test_new_members_are_added_and_static_class_and_property_members_updated(self) -> None:
        source = (
            "class Tool:\n"
            "    @staticmethod\n"
            "    def make():\n"
            "        return {result}\n"
            "\n"
            "    @classmethod\n"
            "    def kind(cls):\n"
            "        return cls.__name__ + '{suffix}'\n"
            "\n"
            "    @property\n"
            "    def level(self):\n"
            "        return {result}\n"
        )
        added_members = (
            "\n"
            "    @level.setter\n"
            "    def level(self, value):\n"
            "        self.stored = value\n"
            "\n"
            "    def added(self):\n"
            "        return 'added'\n"
        )
        path = self.write("hr_members.py", source.format(result=1, suffix=""))
        module = self.load("hr_members")
        tool = module.Tool()
        make = module.Tool.make

        self.write("hr_members.py", source.format(result=2, suffix="!") + added_members)
        self.reload_files(path)

        self.assertEqual(make(), 2)
        self.assertEqual(module.Tool.kind(), "Tool!")
        self.assertEqual(tool.level, 2)
        tool.level = 5
        self.assertEqual(tool.stored, 5)
        self.assertEqual(tool.added(), "added")

    def test_method_that_starts_and_stops_using_super_keeps_identity(self) -> None:
        source = """
            class Base:
                def name(self, suffix=""):
                    return "base" + suffix

            class Child(Base):
                def name(self, suffix="{suffix}"):
                    return {body}
        """
        path = self.write("hr_super_added.py", source.format(body='"child"', suffix=""))
        module = self.load("hr_super_added")
        child_class = module.Child
        method = child_class.__dict__["name"]
        instance = module.Child()
        bound = instance.name

        bodies = {
            '"child-" + super().name(suffix)': "child-base!",
            '"kid-" + super().name(suffix)': "kid-base!",
            '"plain" + suffix': "plain!",
        }
        for body, expected in bodies.items():
            self.write("hr_super_added.py", source.format(body=body, suffix="!"))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_super_added"])
            self.assertIs(module.Child, child_class)
            self.assertIs(child_class.__dict__["name"], method)
            self.assertEqual((instance.name(), bound(), module.Child().name()), (expected,) * 3)
            self.assertEqual(str(inspect.signature(method)), "(self, suffix='!')")
            self.assertEqual(method.__defaults__, ("!",))

    def test_super_calls_work_for_old_instances_methods_and_classes(self) -> None:
        source = """
            class Base:
                def name(self):
                    return "base"

            class Child(Base):
                def name(self):
                    return "{prefix}-" + super().name()
        """
        path = self.write("hr_super.py", source.format(prefix="child"))
        module = self.load("hr_super")
        old_child_class = module.Child
        instance = module.Child()
        bound = instance.name

        self.write("hr_super.py", source.format(prefix="kid"))
        self.reload_files(path)

        self.assertEqual(instance.name(), "kid-base")
        self.assertEqual(bound(), "kid-base")
        self.assertEqual(old_child_class().name(), "kid-base")

    def test_subclass_in_other_module_inherits_reloaded_code(self) -> None:
        source = "class Base:\n    def value(self):\n        return {result}\n"
        path = self.write("hr_base.py", source.format(result=1))
        self.write("hr_child.py", "from hr_base import Base\n\nclass Child(Base):\n    pass\n")
        module_base = self.load("hr_base")
        module_child = self.load("hr_child")
        child = module_child.Child()

        self.write("hr_base.py", source.format(result=2))
        self.reload_files(path)

        self.assertEqual(child.value(), 2)
        self.assertIsInstance(child, module_base.Base)
        self.assertTrue(issubclass(module_child.Child, module_base.Base))

    def test_abstract_base_subclass_in_other_module_inherits_reloaded_code(self) -> None:
        source = """
            import abc

            class Base(abc.ABC):
                @abc.abstractmethod
                def kind(self): ...

                def describe(self):
                    return "{prefix}:" + self.kind()
        """
        path = self.write("hr_abc.py", source.format(prefix="v1"))
        self.write("hr_abc_impl.py", "from hr_abc import Base\n\nclass Impl(Base):\n    def kind(self):\n        return 'impl'\n")
        module = self.load("hr_abc")
        impl_module = self.load("hr_abc_impl")
        impl = impl_module.Impl()

        self.write("hr_abc.py", source.format(prefix="v2"))
        self.reload_files(path)

        self.assertEqual(impl.describe(), "v2:impl")
        self.assertIsInstance(impl, module.Base)
        self.assertEqual(impl_module.Impl().describe(), "v2:impl")

    def test_frozen_dataclass_keeps_identity(self) -> None:
        source = """
            from dataclasses import dataclass

            @dataclass(frozen=True)
            class Item:
                count: int

                def doubled(self):
                    return self.count * {factor}
        """
        path = self.write("hr_dataclass.py", source.format(factor=2))
        module = self.load("hr_dataclass")
        item_class = module.Item
        item = module.Item(3)

        self.write("hr_dataclass.py", source.format(factor=3))
        self.reload_files(path)

        self.assertIs(module.Item, item_class)
        self.assertEqual(item.doubled(), 9)
        self.assertEqual(item, module.Item(3))

    def test_slotted_class_keeps_identity(self) -> None:
        source = """
            class Point:
                __slots__ = ("x",)

                def __init__(self):
                    self.x = 1

                def value(self):
                    return self.x + {offset}
        """
        path = self.write("hr_slots.py", source.format(offset=0))
        module = self.load("hr_slots")
        old_class = module.Point
        point = module.Point()

        self.write("hr_slots.py", source.format(offset=10))
        self.reload_files(path)

        self.assertIs(module.Point, old_class)
        self.assertEqual(point.value(), 11)

    def test_nested_class_keeps_identity(self) -> None:
        source = "class Outer:\n    class Inner:\n        def value(self):\n            return {result}\n"
        path = self.write("hr_nested.py", source.format(result=1))
        module = self.load("hr_nested")
        inner_class = module.Outer.Inner
        inner = inner_class()

        self.write("hr_nested.py", source.format(result=2))
        self.reload_files(path)

        self.assertIs(module.Outer.Inner, inner_class)
        self.assertEqual(inner.value(), 2)

    def test_class_with_changed_bases_rejects_the_reload(self) -> None:
        source = """
            class First:
                def value(self):
                    return {first}

            class Second:
                def value(self):
                    return 2

            class Thing({base}):
                pass
        """
        path = self.write("hr_rebased.py", source.format(first=1, base="First"))
        self.write("hr_rebased_user.py", "from hr_rebased import Thing\n")
        module = self.load("hr_rebased")
        user = self.load("hr_rebased_user")
        old_class = module.Thing
        thing = module.Thing()

        self.write("hr_rebased.py", source.format(first=10, base="Second"))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {"hr_rebased": "class Thing: its base classes changed"})
        self.assertIs(module.Thing, old_class)
        self.assertIs(user.Thing, old_class)
        self.assertIs(type(thing), old_class)
        # Nothing in the module is updated, including the changes that could be applied on their own.
        self.assertEqual(thing.value(), 1)

    def test_enum_with_unchanged_members_keeps_identity(self) -> None:
        source = "import enum\n\nclass Mode(enum.Enum):\n    IDLE = 1\n\n    def label(self):\n        return '{label}'\n"
        path = self.write("hr_enum_same.py", source.format(label="old"))
        module = self.load("hr_enum_same")
        mode_class = module.Mode
        idle = module.Mode.IDLE

        self.write("hr_enum_same.py", source.format(label="new"))
        self.reload_files(path)

        self.assertIs(module.Mode, mode_class)
        self.assertIs(module.Mode.IDLE, idle)
        self.assertEqual(idle.label(), "new")

    def test_enum_whose_values_refer_to_other_enum_members_keeps_identity(self) -> None:
        source = """
            import enum

            class Kind(enum.Enum):
                A = 1

            class Mode(enum.Enum):
                DEFAULT = Kind.A

            def other():
                return {result}
        """
        path = self.write("hr_enum_ref.py", source.format(result=1))
        module = self.load("hr_enum_ref")
        kind, mode = module.Kind, module.Mode

        self.write("hr_enum_ref.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {})
        self.assertIs(module.Mode, mode)
        self.assertIs(module.Mode.DEFAULT.value, kind.A)

    def test_added_classes_derive_from_kept_classes(self) -> None:
        source = "class Base:\n    pass\n{added}"
        path = self.write("hr_new_sub.py", source.format(added=""))
        module = self.load("hr_new_sub")
        base = module.Base

        self.write("hr_new_sub.py", source.format(added="\nclass Added(Base):\n    pass\n"))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {})
        self.assertIs(module.Base, base)
        self.assertIs(module.Added.__base__, base)
        self.assertIsInstance(module.Added(), base)

    def test_removed_abstract_method_is_no_longer_abstract(self) -> None:
        source = """
            import abc

            class Shape(abc.ABC):
                {decorator}
                def area(self):
                    return 1
        """
        path = self.write("hr_abstract.py", source.format(decorator="@abc.abstractmethod"))
        self.write("hr_abstract_impl.py", "from hr_abstract import Shape\n\nclass Square(Shape):\n    pass\n")
        module = self.load("hr_abstract")
        impl = self.load("hr_abstract_impl")
        with self.assertRaises(TypeError):
            module.Shape()

        self.write("hr_abstract.py", source.format(decorator="# no longer abstract"))
        self.reload_files(path)

        self.assertEqual(module.Shape().area(), 1)
        self.assertEqual(impl.Square().area(), 1)

    def test_class_created_by_a_module_metaclass_and_dead_weak_proxies(self) -> None:
        source = (
            "import weakref\n\n"
            "class Meta(type):\n    pass\n\n"
            "class Thing(metaclass=Meta):\n    def value(self):\n        return {result}\n\n"
            "class _Target:\n    pass\n\n"
            "DEAD_PROXIES = [weakref.proxy(_Target())]\n{added}"
        )
        path = self.write("hr_meta.py", source.format(result=1, added=""))
        module = self.load("hr_meta")
        meta, thing = module.Meta, module.Thing

        self.write("hr_meta.py", source.format(result=2, added="\nclass Added(metaclass=Meta):\n    pass\n"))
        report = self.reload_files(path)

        self.assertEqual(report.failed, {})
        self.assertIs(module.Thing, thing)
        self.assertEqual(thing().value(), 2)
        self.assertIs(type(module.Added), meta)

    def test_enum_with_changed_members_rejects_the_reload(self) -> None:
        source = "import enum\n\nclass Mode(enum.Enum):\n    IDLE = {value}\n"
        path = self.write("hr_enum.py", source.format(value=1))
        module = self.load("hr_enum")
        old_class = module.Mode

        self.write("hr_enum.py", source.format(value=2))
        report = self.reload_files(path)

        self.assertEqual(report.failed, {})
        self.assertEqual(report.rejected, {"hr_enum": "class Mode: its enum members changed"})
        self.assertIs(module.Mode, old_class)
        self.assertEqual(module.Mode.IDLE.value, 1)

    def test_reload_that_raises_after_an_identity_change_is_rejected(self) -> None:
        source = "class First:\n    pass\n\nclass Second:\n    pass\n\nclass Thing({base}):\n    pass\n{tail}"
        path = self.write("hr_reject_raise.py", source.format(base="First", tail=""))
        module = self.load("hr_reject_raise")
        thing = module.Thing

        self.write("hr_reject_raise.py", source.format(base="Second", tail="raise RuntimeError('boom')\n"))
        report = self.reload_files(path)

        self.assertEqual(report.failed, {})
        self.assertEqual(
            report.rejected,
            {"hr_reject_raise": "class Thing: its base classes changed; re-executing the module then raised RuntimeError: boom"},
        )
        self.assertIs(module.Thing, thing)

    def test_rejected_reload_points_registrations_back_at_previous_classes(self) -> None:
        self.write(
            "hr_reject_registry.py",
            """
            ROUTES = {}

            class View:
                def __init_subclass__(cls, **kwargs):
                    super().__init_subclass__(**kwargs)
                    ROUTES[cls.route] = cls
            """,
        )
        source = """
            from hr_reject_registry import View

            class Inventory(View):
                route = "inventory"

            class Helper({helper_base}):
                pass
        """
        path = self.write("hr_reject_views.py", source.format(helper_base="object"))
        registry = self.load("hr_reject_registry")
        module = self.load("hr_reject_views")
        inventory = module.Inventory

        self.write("hr_reject_views.py", source.format(helper_base="dict"))
        report = self.reload_files(path)

        self.assertIn("hr_reject_views", report.rejected)
        self.assertIs(module.Inventory, inventory)
        self.assertIs(registry.ROUTES["inventory"], inventory)

    def test_rejected_reload_lets_previous_version_undo_before_reload(self) -> None:
        source = """
            import enum

            registered = True

            class Mode(enum.Enum):
                IDLE = {value}

            def __before_reload__():
                global registered
                registered = False
                return "teardown"

            def __after_reload__(state):
                global registered
                registered = state == "teardown"
        """
        path = self.write("hr_reject_hooks.py", source.format(value=1))
        module = self.load("hr_reject_hooks")

        self.write("hr_reject_hooks.py", source.format(value=2))
        report = self.reload_files(path)

        self.assertIn("hr_reject_hooks", report.rejected)
        self.assertTrue(module.registered)

    def test_class_attributes_keep_their_values_unless_changed_or_listed(self) -> None:
        source = """
            class Config:
                LIMIT = {limit}
                label = "a"
                counter = 0
                registry = []
                __slots__ = ("slot",)
                __reload_use_new__ = ("counter", "slot")

                def value(self):
                    return {limit}
        """
        path = self.write("hr_class_state.py", source.format(limit=1))
        module = self.load("hr_class_state")
        module.Config.registry.append("kept")
        module.Config.label = "set at runtime"
        module.Config.counter = 7
        config = module.Config()
        config.slot = "slot"

        self.write("hr_class_state.py", source.format(limit=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_class_state"])
        self.assertEqual((module.Config.LIMIT, module.Config.counter), (2, 0))
        self.assertEqual((module.Config.label, module.Config.registry), ("set at runtime", ["kept"]))
        self.assertEqual((config.slot, config.value()), ("slot", 2))
        self.assertEqual(self.warnings, [])

    def test_registrations_made_while_reloading_refer_to_previous_objects(self) -> None:
        self.write(
            "hr_registry.py",
            """
            ROUTES = {}
            HANDLERS = []

            class View:
                def __init_subclass__(cls, **kwargs):
                    super().__init_subclass__(**kwargs)
                    ROUTES[cls.route] = cls
            """,
        )
        source = """
            from hr_registry import HANDLERS, View

            class Inventory(View):
                route = "inventory"

                def title(self):
                    return "{title}"

            class Handler:
                pass

            HANDLERS.append(Handler())
        """
        path = self.write("hr_views.py", source.format(title="old"))
        registry = self.load("hr_registry")
        module = self.load("hr_views")
        inventory_class = module.Inventory

        self.write("hr_views.py", source.format(title="new"))
        self.reload_files(path)

        self.assertIs(module.Inventory, inventory_class)
        self.assertIs(registry.ROUTES["inventory"], inventory_class)
        self.assertEqual(registry.ROUTES["inventory"]().title(), "new")
        self.assertEqual(len(registry.HANDLERS), 2)
        self.assertTrue(all(type(handler) is module.Handler for handler in registry.HANDLERS))


class UnrealTypeTests(HotReloadTestCase):
    def test_unchanged_unreal_types_keep_identity(self) -> None:
        source = """
            import ue

            @ue.uenum()
            class State(ue.EnumBase):
                Idle = ue.uvalue(0)

                def describe(self):
                    return "{label}"

            @ue.ustruct()
            class Stats(ue.WrapperBase):
                Health = ue.uproperty(int)

            @ue.uclass()
            class Actorish(ue.WrapperBase):
                Speed = ue.uproperty(float)

                @ue.ufunction(Ret=int)
                def Answer(self):
                    return {result} * 10

                def value(self):
                    return {result}
        """
        path = self.write("hr_unreal.py", source.format(label="old", result=1))
        self.write("hr_unreal_user.py", "from hr_unreal import Actorish\n")
        module = self.load("hr_unreal")
        user = self.load("hr_unreal_user")
        state, stats, actorish = module.State, module.Stats, module.Actorish
        instance = module.Actorish()

        self.write("hr_unreal.py", source.format(label="new", result=2))
        report = self.reload_files(path)

        self.assertIs(module.State, state)
        self.assertIs(module.Stats, stats)
        self.assertIs(module.Actorish, actorish)
        self.assertIs(user.Actorish, actorish)
        self.assertEqual(instance.value(), 2)
        self.assertEqual(instance.Answer(), 20)
        self.assertEqual(module.State.describe(0), "new")
        self.assertEqual(report.rejected, {})
        for cls in (state, stats, actorish):
            self.assertNotIn("__reload_previous__", cls.__dict__)

    def test_failed_reload_leaves_kept_unreal_types_unchanged(self) -> None:
        source = """
            import ue

            @ue.uclass()
            class Actorish(ue.WrapperBase):
                @ue.ufunction(Ret=int)
                def Answer(self):
                    return {result}

                def value(self):
                    return {result}
            {tail}
        """
        path = self.write("hr_unreal_fail.py", source.format(result=1, tail=""))
        module = self.load("hr_unreal_fail")
        instance = module.Actorish()

        self.write("hr_unreal_fail.py", source.format(result=2, tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_unreal_fail", report.failed)
        self.assertEqual((instance.Answer(), instance.value()), (1, 1))

    def test_unreal_type_whose_python_bases_changed_rejects_the_reload(self) -> None:
        source = """
            import ue

            class First:
                def mixin(self):
                    return "first"

            class Second:
                def mixin(self):
                    return "second"

            @ue.uclass()
            class Actorish(ue.WrapperBase, {mixin}):
                pass
        """
        path = self.write("hr_unreal_mixin.py", source.format(mixin="First"))
        module = self.load("hr_unreal_mixin")
        old_class = module.Actorish

        self.write("hr_unreal_mixin.py", source.format(mixin="Second"))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {"hr_unreal_mixin": "the base classes of Unreal type Actorish changed"})
        self.assertIs(module.Actorish, old_class)
        self.assertEqual(module.Actorish().mixin(), "first")

    def test_unreal_type_with_changed_definition_rejects_the_reload(self) -> None:
        source = (
            "import ue\n\n@ue.uclass()\nclass Actorish(ue.WrapperBase):\n    Speed = ue.uproperty({kind})\n\n"
            "    def value(self):\n        return {result}\n"
        )
        path = self.write("hr_unreal_changed.py", source.format(kind="float", result=1))
        self.write("hr_unreal_changed_user.py", "from hr_unreal_changed import Actorish\n")
        module = self.load("hr_unreal_changed")
        user = self.load("hr_unreal_changed_user")
        old_class = module.Actorish
        instance = module.Actorish()

        self.write("hr_unreal_changed.py", source.format(kind="int", result=2))
        report = self.reload_files(path)

        self.assertEqual(report.failed, {})
        self.assertIn("the definition of Unreal type 'Actorish' changed", report.rejected["hr_unreal_changed"])
        self.assertIs(module.Actorish, old_class)
        self.assertIs(user.Actorish, old_class)
        self.assertEqual(instance.value(), 1)
        for marker in ("__reload_previous__", "__reload_functions__", "__reload_rejected__"):
            self.assertNotIn(marker, old_class.__dict__)

    def test_unreal_type_without_its_decorator_rejects_the_reload(self) -> None:
        source = "import ue\n\n{decorator}\nclass Actorish(ue.WrapperBase):\n    pass\n"
        path = self.write("hr_unreal_undecorated.py", source.format(decorator="@ue.uclass()"))
        module = self.load("hr_unreal_undecorated")
        old_class = module.Actorish

        self.write("hr_unreal_undecorated.py", source.format(decorator=""))
        report = self.reload_files(path)

        self.assertIn("is not declared with ue.uclass", report.rejected["hr_unreal_undecorated"])
        self.assertIs(module.Actorish, old_class)

    def test_python_class_that_becomes_an_unreal_type_rejects_the_reload(self) -> None:
        source = "import ue\n\nclass Thing({base}):\n    pass\n"
        path = self.write("hr_unreal_kind.py", source.format(base="object"))
        module = self.load("hr_unreal_kind")
        old_class = module.Thing

        self.write("hr_unreal_kind.py", source.format(base="ue.WrapperBase"))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {"hr_unreal_kind": "Thing changed between a Python class and an Unreal type"})
        self.assertIs(module.Thing, old_class)


class ModuleStateTests(HotReloadTestCase):
    def test_state_globals_keep_previous_values(self) -> None:
        source = "LIMIT = {limit}\n_cache = {{}}\n_counter = 0\n"
        path = self.write("hr_state.py", source.format(limit=1))
        module = self.load("hr_state")
        module._cache["key"] = "kept"
        module._counter = 5

        self.write("hr_state.py", source.format(limit=2))
        report = self.reload_files(path)

        self.assertEqual(module.LIMIT, 2)
        self.assertEqual(module._cache, {"key": "kept"})
        self.assertEqual(module._counter, 5)
        self.assertEqual(report.kept, 2)
        self.assertEqual(self.warnings, [])

    def test_use_new_names_take_the_values_of_unchanged_statements(self) -> None:
        source = 'LIMIT = 1\nNAME = "a"\n__reload_use_new__ = {use_new}\n\ndef value():\n    return {result}\n'
        path = self.write("hr_use_new.py", source.format(use_new='("LIMIT",)', result=1))
        module = self.load("hr_use_new")
        module.LIMIT, module.NAME = 5, "set at runtime"

        self.write("hr_use_new.py", source.format(use_new='("LIMIT",)', result=2))
        self.reload_files(path)

        self.assertEqual((module.LIMIT, module.NAME, module.value()), (1, "set at runtime", 2))

        module.LIMIT = 6
        self.write("hr_use_new.py", source.format(use_new='"NAME"', result=3))
        self.reload_files(path)

        self.assertEqual((module.LIMIT, module.NAME, module.value()), (6, "a", 3))

    def test_kept_instance_global_runs_reloaded_code(self) -> None:
        source = "class Service:\n    def value(self):\n        return {result}\n\n_service = Service()\n"
        path = self.write("hr_service.py", source.format(result=1))
        module = self.load("hr_service")
        service = module._service

        self.write("hr_service.py", source.format(result=2))
        self.reload_files(path)

        self.assertIs(module._service, service)
        self.assertIs(type(service), module.Service)
        self.assertEqual(service.value(), 2)

    def test_reload_hooks_pass_state_from_old_to_new_module(self) -> None:
        source = """
            VERSION = {version}
            RESTORED = None

            def __before_reload__():
                return {{"version": VERSION}}

            def __after_reload__(state):
                global RESTORED
                RESTORED = state
        """
        path = self.write("hr_hooks.py", source.format(version=1))
        module = self.load("hr_hooks")

        self.write("hr_hooks.py", source.format(version=2))
        self.reload_files(path)

        self.assertEqual(module.VERSION, 2)
        self.assertEqual(module.RESTORED, {"version": 1})

    def test_failing_before_reload_hook_skips_module(self) -> None:
        source = "VALUE = {value}\n\ndef __before_reload__():\n    raise RuntimeError('not now')\n"
        path = self.write("hr_veto.py", source.format(value=1))
        module = self.load("hr_veto")

        self.write("hr_veto.py", source.format(value=2))
        report = self.reload_files(path)

        self.assertIn("not now", report.failed["hr_veto"])
        self.assertEqual(module.VALUE, 1)

    def test_failed_reload_lets_previous_version_undo_before_reload(self) -> None:
        source = """
            registered = True

            def __before_reload__():
                global registered
                registered = False
                return "teardown"

            def __after_reload__(state):
                global registered
                registered = state == "teardown"
        """
        path = self.write("hr_balance.py", source)
        module = self.load("hr_balance")

        self.write("hr_balance.py", source + "\nraise RuntimeError('boom')\n")
        report = self.reload_files(path)

        self.assertIn("hr_balance", report.failed)
        self.assertTrue(module.registered)

    def test_failed_reload_keeps_previous_module(self) -> None:
        path = self.write("hr_fail.py", "def value():\n    return 1\n")
        module = self.load("hr_fail")
        captured = module.value

        self.write("hr_fail.py", "def value():\n    return 2\n\nraise RuntimeError('boom')\n")
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, [])
        self.assertIn("hr_fail", report.failed)
        self.assertIn("boom", report.failed["hr_fail"])
        self.assertEqual(len(self.errors), 1)
        self.assertIs(module.value, captured)
        self.assertEqual(module.value(), 1)

        self.write("hr_fail.py", "def value():\n    return 3\n")
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_fail"])
        self.assertEqual(captured(), 3)

    def test_syntax_error_keeps_previous_module(self) -> None:
        path = self.write("hr_syntax.py", "def value():\n    return 1\n")
        module = self.load("hr_syntax")

        self.write("hr_syntax.py", "def value(:\n    return 2\n")
        report = self.reload_files(path)

        self.assertIn("hr_syntax", report.failed)
        self.assertEqual(module.value(), 1)


class FileSelectionTests(HotReloadTestCase):
    def test_unloaded_and_unknown_files_are_ignored(self) -> None:
        path = self.write("hr_unloaded.py", "VALUE = 1\n")
        self.module_names.append("hr_unloaded")

        report = self.reload_files(path, self.root / "missing.py")

        self.assertEqual(report.reloaded, [])
        self.assertEqual(report.failed, {})
        self.assertNotIn("hr_unloaded", sys.modules)

    def test_package_init_and_submodule_are_matched(self) -> None:
        init_path = self.write("hr_pkg/__init__.py", "from .sub import value\n")
        sub_path = self.write("hr_pkg/sub.py", "def value():\n    return 1\n")
        self.module_names.append("hr_pkg.sub")
        package = self.load("hr_pkg")

        self.write("hr_pkg/sub.py", "def value():\n    return 2\n")
        report = self.reload_files(init_path, sub_path)

        self.assertEqual(report.reloaded, ["hr_pkg.sub", "hr_pkg"])
        self.assertEqual(package.value(), 2)

    def test_dependencies_reload_before_importers(self) -> None:
        source_a = 'LIMIT = {limit}\n__reload_use_new__ = "LIMIT"\n'
        path_a = self.write("hr_dep_a.py", source_a.format(limit=1))
        path_b = self.write(
            "hr_dep_b.py",
            'from hr_dep_a import LIMIT\nDOUBLE = LIMIT * 2\n__reload_use_new__ = ("LIMIT", "DOUBLE")\n',
        )
        self.load("hr_dep_a")
        module_b = self.load("hr_dep_b")

        self.write("hr_dep_a.py", source_a.format(limit=5))
        report = self.reload_files(path_b, path_a)

        self.assertEqual(report.reloaded, ["hr_dep_a", "hr_dep_b"])
        self.assertEqual(module_b.DOUBLE, 10)

    def test_stale_bytecode_with_same_size_and_mtime_is_not_used(self) -> None:
        path = self.write("hr_pyc.py", "def value():\n    return 1\n")
        stat = path.stat()
        module = self.load("hr_pyc")
        self.assertTrue(Path(module.__cached__).is_file())

        self.write("hr_pyc.py", "def value():\n    return 2\n")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.reload_files(path)

        self.assertEqual(module.value(), 2)

    def test_reload_modules_by_name(self) -> None:
        self.write("hr_named.py", "def value():\n    return 1\n")
        module = self.load("hr_named")

        self.write("hr_named.py", "def value():\n    return 2\n")
        report = ue_hotreload.reload_modules(["hr_named", "hr_not_loaded"])

        self.assertEqual(report.reloaded, ["hr_named"])
        self.assertEqual(module.value(), 2)


class UpdateFailureTests(HotReloadTestCase):
    def test_error_while_checking_keeps_previous_module(self) -> None:
        source = """
            import enum

            class Token:
                def __eq__(self, other):
                    raise ValueError("cannot compare")

                __hash__ = object.__hash__

            class Mode(enum.Enum):
                A = Token()

            def top():
                return {result}
        """
        path = self.write("hr_check_raises.py", source.format(result=1))
        module = self.load("hr_check_raises")
        mode, member, top = module.Mode, module.Mode.A, module.top

        self.write("hr_check_raises.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertIn("cannot compare", report.failed["hr_check_raises"])
        self.assertIs(module.Mode, mode)
        self.assertIs(module.Mode.A, member)
        self.assertIs(module.top, top)
        self.assertEqual(top(), 1)

    def test_error_while_updating_undoes_the_update(self) -> None:
        self.write(
            "hr_guard.py",
            """
            ROUTES = {}

            class Guard(type):
                def __new__(metaclass, name, bases, namespace):
                    cls = super().__new__(metaclass, name, bases, namespace)
                    ROUTES[name] = cls
                    return cls

                def __setattr__(cls, key, value):
                    if key == "locked":
                        raise AttributeError("read-only class setting")
                    super().__setattr__(key, value)
            """,
        )
        source = """
            from hr_guard import Guard

            def top():
                return {result}

            class Screen(metaclass=Guard):
                def render(self):
                    return {result}
            {extra}
        """
        path = self.write("hr_apply_raises.py", source.format(result=1, extra=""))
        guard = self.load("hr_guard")
        module = self.load("hr_apply_raises")
        screen, top, instance = module.Screen, module.top, module.Screen()

        self.write("hr_apply_raises.py", source.format(result=2, extra="    locked = 100"))
        report = self.reload_files(path)

        self.assertIn("read-only class setting", report.failed["hr_apply_raises"])
        self.assertEqual(report.functions, 0)
        self.assertIs(module.Screen, screen)
        self.assertIs(guard.ROUTES["Screen"], screen)
        self.assertEqual((top(), instance.render()), (1, 1))
        self.assertNotIn("locked", screen.__dict__)

        self.write("hr_apply_raises.py", source.format(result=3, extra=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_apply_raises"])
        self.assertEqual((top(), instance.render()), (3, 3))


class ReloadedDefinitionTests(HotReloadTestCase):
    def test_use_new_names_do_not_replace_definitions(self) -> None:
        source = """
            import enum
            from dataclasses import dataclass

            __reload_use_new__ = ("Point", "Mode", "Plain", "LIMIT")
            LIMIT = {result}

            @dataclass(slots=True)
            class Point:
                x: int = {result}

            Mode = enum.Enum("Mode", {{"A": 1}})

            class Plain:
                def value(self):
                    return {result}
        """
        path = self.write("hr_use_new_definitions.py", source.format(result=1))
        module = self.load("hr_use_new_definitions")
        point, mode, member, plain = module.Point, module.Mode, module.Mode.A, module.Plain
        point_instance, plain_instance = module.Point(), module.Plain()

        self.write("hr_use_new_definitions.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_use_new_definitions"])
        self.assertEqual(module.LIMIT, 2)
        self.assertIs(module.Point, point)
        self.assertIs(type(point_instance), module.Point)
        self.assertEqual(module.Point().x, 2)
        self.assertIs(module.Mode, mode)
        self.assertIs(module.Mode.A, member)
        self.assertIs(module.Plain, plain)
        self.assertEqual(plain_instance.value(), 2)
        self.assertEqual(len(self.warnings), 1)
        for name in ("Point", "Mode", "Plain"):
            self.assertIn(name, self.warnings[0])

    def test_added_slotted_dataclass_derives_from_kept_class(self) -> None:
        source = "from dataclasses import dataclass\n\nclass Root:\n    pass\n"
        path = self.write("hr_added_slots.py", source)
        module = self.load("hr_added_slots")
        root = module.Root

        self.write("hr_added_slots.py", source + "\n@dataclass(slots=True)\nclass Added(Root):\n    x: int = 1\n")
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_added_slots"])
        self.assertIs(module.Root, root)
        self.assertIs(module.Added.__base__, root)
        self.assertIsInstance(module.Added(), root)

    def test_factory_made_unreal_types_keep_identity(self) -> None:
        source = """
            import ue

            def make_class():
                @ue.uclass()
                class LocalActor(ue.WrapperBase):
                    @ue.ufunction(Ret=int)
                    def Answer(self):
                        return 1

                return LocalActor

            def make_enum():
                @ue.uenum()
                class LocalState(ue.EnumBase):
                    Idle = ue.uvalue(0)

                return LocalState

            Actor = make_class()
            State = make_enum()

            def helper():
                return {result}
        """
        path = self.write("hr_unreal_factory.py", source.format(result=1))
        module = self.load("hr_unreal_factory")
        actor, state = module.Actor, module.State

        self.write("hr_unreal_factory.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {})
        self.assertEqual(report.reloaded, ["hr_unreal_factory"])
        self.assertIs(module.Actor, actor)
        self.assertIs(module.State, state)
        self.assertIs(_fake_types["LocalActor"], actor)
        self.assertIs(_fake_types["LocalState"], state)
        self.assertEqual(module.helper(), 2)

    def test_unreal_type_added_with_an_existing_name_rejects_the_reload(self) -> None:
        source = "import ue\n\n@ue.uclass()\nclass Shared(ue.WrapperBase):\n    pass\n"
        path = self.write("hr_unreal_same_name.py", source)
        module = self.load("hr_unreal_same_name")
        shared = module.Shared

        self.write("hr_unreal_same_name.py", source + "\nclass Scope:\n    @ue.uclass()\n    class Shared(ue.WrapperBase):\n        pass\n")
        report = self.reload_files(path)

        self.assertIn("a generated type with that name already exists", report.rejected["hr_unreal_same_name"])
        self.assertNotIn("Scope", vars(module))
        self.assertIs(module.Shared, shared)
        self.assertIs(_fake_types["Shared"], shared)

    def test_unreal_types_added_by_a_failed_reload_are_discarded(self) -> None:
        source = "import ue\n\n@ue.uclass()\nclass Anchor(ue.WrapperBase):\n    pass\n"
        added = "\n@ue.uclass()\nclass Ghost(ue.WrapperBase):\n    pass\n\n@ue.uenum()\nclass GhostState(ue.EnumBase):\n    Idle = ue.uvalue(0)\n"
        path = self.write("hr_unreal_ghost.py", source)
        module = self.load("hr_unreal_ghost")

        self.write("hr_unreal_ghost.py", source + added + "\nraise RuntimeError('boom')\n")
        report = self.reload_files(path)

        self.assertIn("hr_unreal_ghost", report.failed)
        self.assertNotIn("Ghost", _fake_types)
        self.assertNotIn("GhostState", _fake_types)
        for cls in (module.Anchor, *_fake_types.values()):
            self.assertNotIn("__reload_discard__", cls.__dict__)

        self.write("hr_unreal_ghost.py", source + added)
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_unreal_ghost"])
        self.assertIs(_fake_types["Ghost"], module.Ghost)
        self.assertIs(_fake_types["GhostState"], module.GhostState)


class RevertedRegistrationTests(HotReloadTestCase):
    VIEWS = """
        ROUTES = {}

        def resolve(route):
            return ROUTES.get(route)

        class View:
            route = None

            def __init_subclass__(cls, **kwargs):
                super().__init_subclass__(**kwargs)
                if cls.__dict__.get("route") is not None:
                    ROUTES[cls.route] = cls
                if cls.__dict__.get("broken", False):
                    raise ValueError("broken after registering")
    """

    SCREENS = """
        from hr_revert_views import View

        class Inventory(View):
            route = "{route}"
            broken = {broken}

            def title(self):
                return {result}
    """

    def load_views(self) -> tuple[Any, Any, Path]:
        self.write("hr_revert_views.py", self.VIEWS)
        path = self.write("hr_revert_screens.py", self.SCREENS.format(route="inventory", broken=False, result=1))
        return self.load("hr_revert_views"), self.load("hr_revert_screens"), path

    def test_registration_made_by_a_class_statement_that_raised_is_reverted(self) -> None:
        views, screens, path = self.load_views()
        inventory = screens.Inventory

        self.write("hr_revert_screens.py", self.SCREENS.format(route="inventory", broken=True, result=2))
        report = self.reload_files(path)

        self.assertIn("broken after registering", report.failed["hr_revert_screens"])
        self.assertIs(views.resolve("inventory"), inventory)
        self.assertEqual(views.resolve("inventory")().title(), 1)

    def test_added_and_renamed_registrations_of_a_failed_reload_are_removed(self) -> None:
        views, screens, path = self.load_views()
        inventory = screens.Inventory
        changed = textwrap.dedent(self.SCREENS.format(route="bag", broken=False, result=2)) + textwrap.dedent(
            """
            class Map(View):
                route = "map"

            raise RuntimeError("boom")
            """
        )

        self.write("hr_revert_screens.py", changed)
        report = self.reload_files(path)

        self.assertIn("hr_revert_screens", report.failed)
        self.assertEqual(views.ROUTES, {"inventory": inventory})

        self.write("hr_revert_screens.py", self.SCREENS.format(route="inventory", broken=False, result=3))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_revert_screens"])
        self.assertEqual(views.ROUTES, {"inventory": inventory})
        self.assertEqual(inventory().title(), 3)

    def test_registrations_appended_by_a_failed_reload_are_removed(self) -> None:
        self.write("hr_revert_handlers.py", "HANDLERS = []\nNAMES = set()\n")
        source = """
            from hr_revert_handlers import HANDLERS, NAMES

            def handler():
                return {result}

            HANDLERS.append(handler)
            NAMES.add(handler)
            {tail}
        """
        path = self.write("hr_revert_handler_user.py", source.format(result=1, tail=""))
        handlers = self.load("hr_revert_handlers")
        module = self.load("hr_revert_handler_user")
        handler = module.handler

        self.write("hr_revert_handler_user.py", source.format(result=2, tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_revert_handler_user", report.failed)
        self.assertEqual(handlers.HANDLERS, [handler])
        self.assertEqual(handlers.NAMES, {handler})
        self.assertEqual(handler(), 1)

    def test_rejected_enum_change_restores_registered_members(self) -> None:
        self.write("hr_revert_enum_registry.py", "ROUTES = {}\n")
        source = """
            import enum
            from hr_revert_enum_registry import ROUTES

            class Mode(enum.Enum):
                A = 1
                B = {b}
                {extra}

            ROUTES["first"] = Mode.A
            ROUTES["second"] = Mode.B
            {extra_route}
        """
        path = self.write("hr_revert_enum.py", source.format(b=2, extra="", extra_route=""))
        registry = self.load("hr_revert_enum_registry")
        module = self.load("hr_revert_enum")
        first, second = module.Mode.A, module.Mode.B

        self.write("hr_revert_enum.py", source.format(b=1, extra="", extra_route=""))
        report = self.reload_files(path)

        self.assertIn("its enum members changed", report.rejected["hr_revert_enum"])
        self.assertEqual(registry.ROUTES, {"first": first, "second": second})

        self.write("hr_revert_enum.py", source.format(b=2, extra="C = 3", extra_route='ROUTES["third"] = Mode.C'))
        report = self.reload_files(path)

        self.assertIn("hr_revert_enum", report.rejected)
        self.assertEqual(registry.ROUTES, {"first": first, "second": second})

    def test_rejected_reload_keeps_registered_instance(self) -> None:
        self.write("hr_revert_singleton.py", "SINGLETONS = {}\n")
        source = """
            from hr_revert_singleton import SINGLETONS

            class Holder:
                __slots__ = {slots}

                def __init__(self):
                    self.x = 1

            SINGLETONS["holder"] = Holder()
        """
        path = self.write("hr_revert_holder.py", source.format(slots='("x",)'))
        registry = self.load("hr_revert_singleton")
        module = self.load("hr_revert_holder")
        holder = registry.SINGLETONS["holder"]
        holder.x = 77

        self.write("hr_revert_holder.py", source.format(slots='("x", "y")'))
        report = self.reload_files(path)

        self.assertIn("its __slots__ changed", report.rejected["hr_revert_holder"])
        self.assertIs(registry.SINGLETONS["holder"], holder)
        self.assertIs(type(holder), module.Holder)
        self.assertEqual(holder.x, 77)

    def test_class_attribute_registration_follows_the_kept_class(self) -> None:
        self.write("hr_revert_class_registry.py", "class Registry:\n    pass\n")
        source = """
            from hr_revert_class_registry import Registry

            class Screen:
                def title(self):
                    return {result}

            Registry.screen = Screen
            {tail}
        """
        path = self.write("hr_revert_class_user.py", source.format(result=1, tail=""))
        registry = self.load("hr_revert_class_registry")
        module = self.load("hr_revert_class_user")
        screen = module.Screen

        for result, tail in ((2, ""), (3, "raise RuntimeError('boom')")):
            self.write("hr_revert_class_user.py", source.format(result=result, tail=tail))
            self.reload_files(path)

            self.assertIs(registry.Registry.screen, screen)
            self.assertIs(registry.Registry.__dict__["screen"], screen)
            self.assertEqual(screen().title(), 2)

    def test_tuples_weak_references_and_bound_methods_follow_kept_class(self) -> None:
        self.write(
            "hr_revert_holders.py",
            """
            import weakref

            PLAIN, ROWS, REFS, BOUND = {}, {}, {}, {}

            def keep(cls):
                PLAIN["node"] = cls
                ROWS["node"] = (cls, "node")
                REFS["node"] = weakref.ref(cls)
                BOUND["node"] = cls.current
                return cls
            """,
        )
        source = """
            from hr_revert_holders import keep

            @keep
            class Node:
                __slots__ = {slots}

                @classmethod
                def current(cls):
                    return cls

                def value(self):
                    return {result}
            {tail}
        """
        path = self.write("hr_revert_node.py", source.format(slots="()", result=1, tail=""))
        holders = self.load("hr_revert_holders")
        module = self.load("hr_revert_node")
        node = module.Node

        attempts = (
            ("reloaded", dict(slots="()", result=2, tail="")),
            ("failed", dict(slots="()", result=3, tail="raise RuntimeError('boom')")),
            ("rejected", dict(slots='("x",)', result=4, tail="")),
        )
        for outcome, values in attempts:
            self.write("hr_revert_node.py", source.format(**values))
            report = self.reload_files(path)

            with self.subTest(outcome):
                self.assertTrue({"reloaded": report.reloaded, "failed": report.failed, "rejected": report.rejected}[outcome])
                self.assertIs(module.Node, node)
                self.assertIs(holders.PLAIN["node"], node)
                self.assertIs(holders.ROWS["node"][0], node)
                self.assertIs(holders.REFS["node"](), node)
                self.assertIs(holders.BOUND["node"].__self__, node)
                self.assertIs(holders.BOUND["node"](), node)
                self.assertEqual(node().value(), 2)


class ReloadModuleTests(HotReloadTestCase):
    def test_reload_module_returns_the_module_or_raises_when_it_kept_its_previous_version(self) -> None:
        source = "import enum\n\nclass Mode(enum.Enum):\n    A = {value}\n\ndef value():\n    return {result}\n"
        self.write("hr_reload_module.py", source.format(value=1, result=1))
        module = self.load("hr_reload_module")

        self.write("hr_reload_module.py", source.format(value=1, result=2))
        self.assertIs(ue_hotreload.reload_module(module), module)
        self.assertEqual(module.value(), 2)

        self.write("hr_reload_module.py", source.format(value=2, result=3))
        with self.assertRaisesRegex(ue_hotreload.ReloadError, "its enum members changed"):
            ue_hotreload.reload_module("hr_reload_module")
        self.assertEqual(module.value(), 2)

        self.write("hr_reload_module.py", source.format(value=1, result=4) + "\nraise RuntimeError('boom')\n")
        with self.assertRaisesRegex(ue_hotreload.ReloadError, "boom"):
            ue_hotreload.reload_module(module)
        self.assertEqual(module.value(), 2)


class CreatedObjectTests(HotReloadTestCase):
    def test_failed_reload_leaves_functions_it_did_not_create_alone(self) -> None:
        self.write(
            "hr_created_lib.py",
            "def shared(self):\n    return 17\n\nclass Stable:\n    handle = shared\n\ncallbacks = {'handler': shared}\n",
        )
        source = "import hr_created_lib\n\nclass Anchor:\n    pass\n"
        path = self.write("hr_created_user.py", source)
        lib = self.load("hr_created_lib")
        self.load("hr_created_user")
        shared = lib.shared

        self.write("hr_created_user.py", source + "\nclass Added:\n    handle = hr_created_lib.shared\n\nraise ValueError('boom')\n")
        report = self.reload_files(path)

        self.assertIn("hr_created_user", report.failed)
        self.assertIs(vars(lib)["shared"], shared)
        self.assertIs(vars(lib.Stable)["handle"], shared)
        self.assertIs(lib.callbacks["handler"], shared)
        self.assertEqual(lib.Stable().handle(), 17)

    def test_failed_reload_that_adds_an_enum_leaves_shared_enum_functions_alone(self) -> None:
        import enum
        import inspect

        source = "import enum\n\nclass Anchor:\n    pass\n"
        path = self.write("hr_created_enum.py", source)
        self.load("hr_created_enum")
        shared = {key: value for key, value in vars(enum.Enum).items() if callable(value) or isinstance(value, staticmethod)}

        self.write("hr_created_enum.py", source + "\nclass Added(enum.Enum):\n    ONE = 1\n\nraise ValueError('boom')\n")
        report = self.reload_files(path)

        def probe(self):
            return 1

        self.assertIn("hr_created_enum", report.failed)
        self.assertEqual({key: vars(enum.Enum).get(key) for key in shared}, shared)
        self.assertEqual(inspect.getfullargspec(probe).args, ["self"])
        self.assertEqual(list(inspect.signature(probe).parameters), ["self"])
        self.assertIs(enum.Enum("Fresh", ("A", "B"))(1).name, "A")

    def test_failed_reload_reverts_lambdas_it_registered(self) -> None:
        self.write("hr_created_hooks.py", "HOOKS = []\n")
        source = "from hr_created_hooks import HOOKS\n\nHOOKS.append(lambda: {value})\n{tail}\n"
        path = self.write("hr_created_hooker.py", source.format(value=1, tail=""))
        hooks = self.load("hr_created_hooks")
        self.load("hr_created_hooker")
        first = hooks.HOOKS[0]

        self.write("hr_created_hooker.py", source.format(value=2, tail="raise ValueError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_created_hooker", report.failed)
        self.assertEqual(hooks.HOOKS, [first])


class FactoryAndUnrealTypeTests(HotReloadTestCase):
    def test_programmatic_unreal_types_keep_identity(self) -> None:
        source = """
            import ue

            def Value(self):
                return {result}

            Actor = ue.uclass()(type("ProgramActor", (ue.WrapperBase,), {{"__module__": __name__, "Value": ue.ufunction(Ret=int)(Value)}}))
            State = ue.uenum()(type("ProgramState", (ue.EnumBase,), {{"__module__": __name__, "One": ue.uvalue({one})}}))

            def helper():
                return {result}
        """
        path = self.write("hr_program.py", source.format(result=1, one=1))
        module = self.load("hr_program")
        actor, state = module.Actor, module.State
        instance = module.Actor()

        self.write("hr_program.py", source.format(result=2, one=1))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_program"])
        self.assertIs(module.Actor, actor)
        self.assertIs(module.State, state)
        self.assertIs(_fake_types["ProgramActor"], actor)
        self.assertEqual(instance.Value(), 2)

        self.write("hr_program.py", source.format(result=3, one=2))
        report = self.reload_files(path)

        self.assertIn("the definition of Unreal type 'ProgramState' changed", report.rejected["hr_program"])
        self.assertIs(_fake_types["ProgramState"], state)
        self.assertEqual(instance.Value(), 2)

    def test_factory_classes_held_only_by_a_registry_keep_identity(self) -> None:
        self.write("hr_factory_rows.py", "ROWS = {}\n")
        source = """
            import enum
            from hr_factory_rows import ROWS

            def install():
                class View:
                    def value(self):
                        return {result}

                class Mode(enum.Enum):
                    ON = 1

                ROWS["view"] = View
                ROWS["mode"] = Mode

            install()
            {tail}
        """
        path = self.write("hr_factory_only.py", source.format(result=1, tail=""))
        rows = self.load("hr_factory_rows").ROWS
        self.load("hr_factory_only")
        view, mode, member = rows["view"], rows["mode"], rows["mode"].ON
        instance = view()

        for result, tail, outcome in ((2, "", "reloaded"), (3, "raise ValueError('boom')", "failed")):
            self.write("hr_factory_only.py", source.format(result=result, tail=tail))
            report = self.reload_files(path)

            with self.subTest(outcome):
                self.assertTrue(report.reloaded if outcome == "reloaded" else report.failed)
                self.assertIs(rows["view"], view)
                self.assertIs(rows["mode"], mode)
                self.assertIs(rows["mode"].ON, member)
                self.assertEqual(instance.value(), 2)

    def test_outer_decorator_changes_to_a_kept_unreal_type_are_undone(self) -> None:
        self.write(
            "hr_outer_bind.py",
            "def bind(version):\n    def attach(cls):\n        def supplied(self):\n            return version\n"
            "        cls.supplied = supplied\n        cls.version = version\n        return cls\n    return attach\n",
        )
        source = """
            import ue
            from hr_outer_bind import bind

            @bind({version})
            @ue.uclass()
            class Decorated(ue.WrapperBase):
                pass
            {tail}
        """
        path = self.write("hr_outer_decorated.py", source.format(version=1, tail=""))
        module = self.load("hr_outer_decorated")
        decorated = module.Decorated
        supplied = decorated.supplied

        self.write("hr_outer_decorated.py", source.format(version=2, tail="raise ValueError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_outer_decorated", report.failed)
        self.assertIs(module.Decorated, decorated)
        self.assertIs(decorated.supplied, supplied)
        self.assertEqual((decorated().supplied(), decorated.version), (1, 1))

    def test_unreal_types_added_by_a_failed_reload_are_discarded_after_an_early_flush(self) -> None:
        source = "import ue\n\n@ue.uclass()\nclass FlushAnchor(ue.WrapperBase):\n    pass\n"
        added = "\n@ue.uclass()\nclass FlushGhost(ue.WrapperBase):\n    pass\n\nue.FlushGeneratedTypeReinstancing()\n"
        path = self.write("hr_unreal_flush.py", source)
        self.load("hr_unreal_flush")

        self.write("hr_unreal_flush.py", source + added + "raise RuntimeError('boom')\n")
        report = self.reload_files(path)

        self.assertIn("hr_unreal_flush", report.failed)
        self.assertNotIn("FlushGhost", _fake_types)


class BaselineRegistrationTests(HotReloadTestCase):
    REGISTRY = """
        ROUTES = {}

        def register(route, view):
            ROUTES[route] = view

        def unregister(route):
            ROUTES.pop(route, None)

        class View:
            route = None

            def __init_subclass__(cls, **kwargs):
                super().__init_subclass__(**kwargs)
                if cls.__dict__.get("route") is not None:
                    register(cls.route, cls)
    """

    def test_first_registration_of_a_failed_reload_is_removed(self) -> None:
        self.write("hr_base_routes.py", self.REGISTRY)
        source = "from hr_base_routes import View\n\nclass Screen(View):\n    route = {route}\n{tail}\n"
        path = self.write("hr_base_first.py", source.format(route=None, tail=""))
        routes = self.load("hr_base_routes").ROUTES
        self.load("hr_base_first")

        self.write("hr_base_first.py", source.format(route="'first'", tail="raise ValueError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_base_first", report.failed)
        self.assertEqual(routes, {})

    def test_entry_that_a_failed_reload_removed_comes_back(self) -> None:
        self.write("hr_base_routes.py", self.REGISTRY)
        source = "from hr_base_routes import View, unregister\n{prefix}\nclass Screen(View):\n    route = '{route}'\n{tail}\n"
        path = self.write("hr_base_rename.py", source.format(prefix="", route="old", tail=""))
        routes = self.load("hr_base_routes").ROUTES
        module = self.load("hr_base_rename")
        screen = module.Screen

        self.write("hr_base_rename.py", source.format(prefix="unregister('old')", route="new", tail="raise ValueError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_base_rename", report.failed)
        self.assertEqual(routes, {"old": screen})

    def test_failed_module_keeps_what_modules_reloaded_before_it_registered(self) -> None:
        self.write("hr_base_slots.py", "SLOTS = {}\n")
        first = "from hr_base_slots import SLOTS\n\nclass A:\n    def value(self):\n        return {result}\n{tail}\n"
        second = "import hr_base_first_module\nfrom hr_base_slots import SLOTS\n\nclass B:\n    def value(self):\n        return {result}\n\nSLOTS['old'] = B\n{tail}\n"
        path_first = self.write("hr_base_first_module.py", first.format(result=1, tail=""))
        path_second = self.write("hr_base_second_module.py", second.format(result=10, tail=""))
        slots = self.load("hr_base_slots").SLOTS
        module_first = self.load("hr_base_first_module")
        module_second = self.load("hr_base_second_module")
        a, b = module_first.A, module_second.B

        self.write("hr_base_first_module.py", first.format(result=2, tail="SLOTS['new'] = A"))
        self.write("hr_base_second_module.py", second.format(result=20, tail="SLOTS['new'] = B\nraise ValueError('boom')"))
        report = self.reload_files(path_first, path_second)

        self.assertEqual(report.reloaded, ["hr_base_first_module"])
        self.assertIn("hr_base_second_module", report.failed)
        self.assertEqual(slots, {"old": b, "new": a})
        self.assertEqual((a().value(), b().value()), (2, 10))

    def test_metaclass_registration_of_a_class_statement_that_raised_is_reverted(self) -> None:
        self.write(
            "hr_base_meta.py",
            "ROUTES = {}\n\nclass Register(type):\n    def __new__(metaclass, name, bases, namespace):\n"
            "        cls = super().__new__(metaclass, name, bases, namespace)\n        ROUTES[name] = cls\n"
            "        if namespace.get('fail'):\n            raise ValueError('after registering')\n        return cls\n",
        )
        source = "from hr_base_meta import Register\n\nclass Screen(metaclass=Register):\n    fail = {fail}\n\n    def value(self):\n        return {result}\n"
        path = self.write("hr_base_meta_screen.py", source.format(fail=False, result=1))
        routes = self.load("hr_base_meta").ROUTES
        module = self.load("hr_base_meta_screen")
        screen = module.Screen

        self.write("hr_base_meta_screen.py", source.format(fail=True, result=2))
        report = self.reload_files(path)

        self.assertIn("after registering", report.failed["hr_base_meta_screen"])
        self.assertIs(routes["Screen"], screen)
        self.assertEqual(routes["Screen"]().value(), 1)

    def test_slots_tuples_and_lists_get_the_previous_registration_back(self) -> None:
        self.write("hr_base_shapes.py", "class Slot:\n    __slots__ = ('cls',)\n\nSLOT = Slot()\nWRAPPED = {}\nLINEAR = []\n")
        source = """
            import hr_base_shapes as shapes

            class A:
                def value(self):
                    return {a}

            class B:
                def value(self):
                    return {b}

            shapes.SLOT.cls = {chosen}
            shapes.WRAPPED["primary"] = ({chosen},)
            shapes.LINEAR[:] = [{chosen}]
            {tail}
        """
        path = self.write("hr_base_models.py", source.format(a=1, b=10, chosen="A", tail=""))
        shapes = self.load("hr_base_shapes")
        module = self.load("hr_base_models")
        a = module.A

        self.write("hr_base_models.py", source.format(a=2, b=10, chosen="A", tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_base_models"])
        self.assertEqual((shapes.SLOT.cls, shapes.WRAPPED["primary"][0], shapes.LINEAR), (a, a, [a]))

        self.write("hr_base_models.py", source.format(a=3, b=30, chosen="B", tail="raise ValueError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_base_models", report.failed)
        self.assertEqual((shapes.SLOT.cls, shapes.WRAPPED["primary"][0], shapes.LINEAR), (a, a, [a]))
        self.assertEqual(shapes.SLOT.cls().value(), 2)

    def test_enum_value_that_refers_to_another_enum_member_keeps_identity(self) -> None:
        source = """
            import enum

            class Kind(enum.Enum):
                A = 1

            class Mode(enum.Enum):
                DEFAULT = ({kind}, "x")

            def unrelated():
                return {result}
        """
        path = self.write("hr_base_compound.py", source.format(kind="Kind.A", result=1))
        module = self.load("hr_base_compound")
        mode, default = module.Mode, module.Mode.DEFAULT

        self.write("hr_base_compound.py", source.format(kind="Kind.A", result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_base_compound"])
        self.assertIs(module.Mode, mode)
        self.assertIs(module.Mode.DEFAULT, default)
        self.assertIs(module.Mode.DEFAULT.value[0], module.Kind.A)
        self.assertEqual(module.unrelated(), 2)

        self.write("hr_base_compound.py", source.format(kind="'other'", result=3))
        report = self.reload_files(path)

        self.assertIn("its enum members changed", report.rejected["hr_base_compound"])


class BatchSettlementTests(HotReloadTestCase):
    VIEWS = """
        ROUTES = {}

        class View:
            route = None

            def __init_subclass__(cls, **kwargs):
                super().__init_subclass__(**kwargs)
                route = cls.__dict__.get("route")
                if route is None:
                    return
                owner = ROUTES.get(route)
                if owner is not None and (owner.__module__, owner.__qualname__) != (cls.__module__, cls.__qualname__):
                    raise RuntimeError(f"route {route} is taken by {owner.__module__}.{owner.__qualname__}")
                ROUTES[route] = cls
    """

    def test_later_module_sees_the_kept_classes_of_an_earlier_module(self) -> None:
        self.write("hr_settle_views.py", self.VIEWS)
        screen_source = "from hr_settle_views import View\n\nclass Screen(View):\n    route = 'screen'\n\n    def value(self):\n        return {result}\n"
        consumer_source = """
            from hr_settle_views import ROUTES
            from hr_settle_screen import Screen

            __reload_use_new__ = ("same_type", "same_instance")
            same_type = ROUTES["screen"] is Screen
            same_instance = isinstance(ROUTES["screen"](), Screen)
            {tail}
        """
        screen_path = self.write("hr_settle_screen.py", screen_source.format(result=1))
        consumer_path = self.write("hr_settle_consumer.py", consumer_source.format(tail=""))
        self.load("hr_settle_views")
        self.load("hr_settle_screen")
        consumer = self.load("hr_settle_consumer")

        self.write("hr_settle_screen.py", screen_source.format(result=2))
        self.write("hr_settle_consumer.py", consumer_source.format(tail="UNRELATED = 2"))
        report = self.reload_files(screen_path, consumer_path)

        self.assertEqual(report.reloaded, ["hr_settle_screen", "hr_settle_consumer"])
        self.assertEqual((consumer.same_type, consumer.same_instance), (True, True))

    def test_failed_module_keeps_what_an_earlier_module_registered_in_a_new_entry(self) -> None:
        self.write("hr_settle_routes.py", "ROUTES = {}\n")
        first = "from hr_settle_routes import ROUTES\n\nclass A:\n    def value(self):\n        return {result}\n{tail}\n"
        second = "import hr_settle_first\nfrom hr_settle_routes import ROUTES\n\nclass B:\n    def value(self):\n        return {result}\n{tail}\n"
        path_first = self.write("hr_settle_first.py", first.format(result=1, tail=""))
        path_second = self.write("hr_settle_second.py", second.format(result=10, tail=""))
        routes = self.load("hr_settle_routes").ROUTES
        a = self.load("hr_settle_first").A
        b = self.load("hr_settle_second").B

        self.write("hr_settle_first.py", first.format(result=2, tail="ROUTES['active'] = A"))
        self.write("hr_settle_second.py", second.format(result=20, tail="ROUTES['active'] = B\nraise ValueError('boom')"))
        report = self.reload_files(path_first, path_second)

        self.assertEqual(report.reloaded, ["hr_settle_first"])
        self.assertIn("hr_settle_second", report.failed)
        self.assertEqual(routes, {"active": a})
        self.assertEqual((a().value(), b().value()), (2, 10))

    def test_later_module_can_take_what_a_failed_module_registered(self) -> None:
        self.write("hr_settle_views.py", self.VIEWS)
        source = "{imports}from hr_settle_views import View\n\nclass {name}(View):\n    route = {route}\n{tail}\n"
        path_a = self.write("hr_settle_claim_a.py", source.format(imports="", name="ScreenA", route=None, tail=""))
        path_b = self.write("hr_settle_claim_b.py", source.format(imports="import hr_settle_claim_a\n", name="ScreenB", route=None, tail=""))
        routes = self.load("hr_settle_views").ROUTES
        self.load("hr_settle_claim_a")
        screen_b = self.load("hr_settle_claim_b").ScreenB

        self.write("hr_settle_claim_a.py", source.format(imports="", name="ScreenA", route="'shared'", tail="raise ValueError('boom')"))
        self.write("hr_settle_claim_b.py", source.format(imports="import hr_settle_claim_a\n", name="ScreenB", route="'shared'", tail=""))
        report = self.reload_files(path_a, path_b)

        self.assertIn("hr_settle_claim_a", report.failed)
        self.assertEqual(report.reloaded, ["hr_settle_claim_b"])
        self.assertIs(routes["shared"], screen_b)

    def test_later_module_does_not_see_what_a_failed_module_registered(self) -> None:
        self.write("hr_settle_refs.py", "REFS = {}\n")
        first = "from hr_settle_refs import REFS\n\nclass Item:\n    def value(self):\n        return {result}\n\nREFS['live'] = Item\n{tail}\n"
        second = "import hr_settle_item\nfrom hr_settle_refs import REFS\n\n__reload_use_new__ = ('observed',)\nobserved = REFS['live']().value()\n{tail}\n"
        path_first = self.write("hr_settle_item.py", first.format(result=1, tail=""))
        path_second = self.write("hr_settle_observer.py", second.format(tail=""))
        refs = self.load("hr_settle_refs").REFS
        item = self.load("hr_settle_item").Item
        observer = self.load("hr_settle_observer")

        self.write("hr_settle_item.py", first.format(result=2, tail="raise ValueError('boom')"))
        self.write("hr_settle_observer.py", second.format(tail="def changed():\n    return 1"))
        report = self.reload_files(path_first, path_second)

        self.assertEqual(report.reloaded, ["hr_settle_observer"])
        self.assertIs(refs["live"], item)
        self.assertEqual(observer.observed, 1)

    def test_later_module_overwriting_a_failed_modules_entry_keeps_its_value(self) -> None:
        self.write("hr_settle_slots.py", "SLOTS = {}\n")
        first = "from hr_settle_slots import SLOTS\n\nclass A:\n    pass\n\nSLOTS['key'] = A\n{tail}\n"
        second = "import hr_settle_overwritten\nfrom hr_settle_slots import SLOTS\n\nclass B:\n    pass\n{tail}\n"
        path_first = self.write("hr_settle_overwritten.py", first.format(tail=""))
        path_second = self.write("hr_settle_overwriter.py", second.format(tail=""))
        slots = self.load("hr_settle_slots").SLOTS
        self.load("hr_settle_overwritten")
        b = self.load("hr_settle_overwriter").B

        self.write("hr_settle_overwritten.py", first.format(tail="raise ValueError('boom')"))
        self.write("hr_settle_overwriter.py", second.format(tail="SLOTS['key'] = B"))
        report = self.reload_files(path_first, path_second)

        self.assertEqual(report.reloaded, ["hr_settle_overwriter"])
        self.assertIs(slots["key"], b)


class FactoryCardinalityTests(HotReloadTestCase):
    SOURCE = "from hr_count_types import TYPES\n\ndef make(key):\n    class View:\n        def tag(self):\n            return key\n    TYPES[key] = View\n"

    def run_factory(self, old_keys: tuple[str, ...], new_keys: tuple[str, ...]) -> tuple[ue_hotreload.ReloadReport, dict[str, Any], Any]:
        self.write("hr_count_types.py", "TYPES = {}\n")
        calls = lambda keys: "".join(f"make({key!r})\n" for key in keys)
        path = self.write("hr_count_products.py", self.SOURCE + calls(old_keys))
        types_registry = self.load("hr_count_types").TYPES
        self.load("hr_count_products")
        old = dict(types_registry)
        instance = old["a"]()

        self.write("hr_count_products.py", self.SOURCE + calls(new_keys) + "\ndef unrelated():\n    return 2\n")
        return self.reload_files(path), {"old": old, "now": types_registry}, instance

    def test_factory_making_more_classes_than_before_rejects_the_reload(self) -> None:
        report, registries, instance = self.run_factory(("a",), ("a", "b"))

        self.assertIn("cannot be matched", report.rejected["hr_count_products"])
        self.assertEqual(registries["now"], registries["old"])
        self.assertEqual(instance.tag(), "a")

    def test_factory_making_several_classes_with_one_name_rejects_the_reload(self) -> None:
        report, registries, instance = self.run_factory(("a", "b"), ("a", "b"))

        self.assertIn("cannot be matched", report.rejected["hr_count_products"])
        self.assertEqual(registries["now"], registries["old"])

    def test_factory_making_one_class_keeps_its_identity(self) -> None:
        report, registries, instance = self.run_factory(("a",), ("a",))

        self.assertEqual(report.reloaded, ["hr_count_products"])
        self.assertIs(registries["now"]["a"], registries["old"]["a"])
        self.assertEqual(instance.tag(), "a")


class RollbackShapeTests(HotReloadTestCase):
    def test_removed_slot_filled_slot_and_reordered_list_are_rolled_back(self) -> None:
        self.write(
            "hr_shape_holders.py",
            "class Holder:\n    __slots__ = ('cls',)\n\nEXISTING = Holder()\nEMPTY = Holder()\nCALLBACKS = []\nREADY = False\n",
        )
        source = """
            import hr_shape_holders as holders

            class A:
                def get(self):
                    return {result}

            class B:
                pass

            if not holders.READY:
                holders.EXISTING.cls = A
                holders.CALLBACKS[:] = [A, B, A]
                holders.READY = True
            {tail}
        """
        path = self.write("hr_shape_views.py", source.format(result=1, tail=""))
        holders = self.load("hr_shape_holders")
        module = self.load("hr_shape_views")
        a, b = module.A, module.B

        tail = "del holders.EXISTING.cls\nholders.EMPTY.cls = A\nholders.CALLBACKS.pop(0)\nraise ValueError('boom')"
        self.write("hr_shape_views.py", source.format(result=2, tail=tail))
        report = self.reload_files(path)

        self.assertIn("hr_shape_views", report.failed)
        self.assertIs(holders.EXISTING.cls, a)
        self.assertFalse(hasattr(holders.EMPTY, "cls"))
        self.assertEqual(holders.CALLBACKS, [a, b, a])

    def test_callback_that_another_modules_factory_made_is_rolled_back(self) -> None:
        self.write(
            "hr_shape_bind.py",
            "HANDLERS = {}\n\ndef bind(key, version):\n    def callback():\n        return version\n    HANDLERS[key] = callback\n    return callback\n",
        )
        source = "import hr_shape_bind\n\nclass View:\n    pass\n\ncallback = hr_shape_bind.bind('cb', {version})\nhr_shape_bind.HANDLERS['class'] = View\n{tail}\n"
        path = self.write("hr_shape_client.py", source.format(version=1, tail=""))
        bind = self.load("hr_shape_bind")
        module = self.load("hr_shape_client")
        callback = module.callback

        self.write("hr_shape_client.py", source.format(version=2, tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_shape_client", report.failed)
        self.assertIs(module.callback, callback)
        self.assertIs(bind.HANDLERS["cb"], callback)
        self.assertEqual(bind.HANDLERS["cb"](), 1)

    def test_module_imported_by_a_failed_reload_keeps_its_registrations(self) -> None:
        self.write("hr_shape_registry.py", "ROUTES = {}\n")
        self.write("hr_shape_fresh.py", "from hr_shape_registry import ROUTES\n\nclass Fresh:\n    pass\n\nROUTES['fresh'] = Fresh\n")
        source = "from hr_shape_registry import ROUTES\n\nclass Old:\n    pass\n\nROUTES['old'] = Old\n{tail}\n"
        path = self.write("hr_shape_importer.py", source.format(tail=""))
        routes = self.load("hr_shape_registry").ROUTES
        old = self.load("hr_shape_importer").Old
        self.module_names.append("hr_shape_fresh")

        self.write("hr_shape_importer.py", source.format(tail="import hr_shape_fresh\nraise ValueError('boom')"))
        report = self.reload_files(path)

        fresh = sys.modules["hr_shape_fresh"]
        self.assertIn("hr_shape_importer", report.failed)
        self.assertEqual(routes, {"old": old, "fresh": fresh.Fresh})
        self.assertIs(fresh.__dict__["Fresh"], fresh.Fresh)


class UnrelatedObjectTests(HotReloadTestCase):
    def test_containers_with_user_iteration_are_read_without_running_it(self) -> None:
        self.write(
            "hr_unrelated_lazy.py",
            "CALLS = []\n\n"
            "class LazyList(list):\n    def __iter__(self):\n        CALLS.append('list')\n        raise RuntimeError('not loaded')\n\n"
            "class LazySet(set):\n    def __iter__(self):\n        CALLS.append('set')\n        raise RuntimeError('not loaded')\n\n"
            "class LazyDict(dict):\n    def __iter__(self):\n        CALLS.append('dict')\n        raise RuntimeError('not loaded')\n\n"
            "    def keys(self):\n        CALLS.append('keys')\n        raise RuntimeError('not loaded')\n\n"
            "class Meta(type):\n    def __getattribute__(cls, name):\n        if name in ('__dict__', '__mro__', '__qualname__'):\n"
            "            CALLS.append(name)\n        return super().__getattribute__(name)\n\n"
            "class Guarded(metaclass=Meta):\n    pass\n\n"
            "ITEMS = (LazyList([1]), LazySet({1}), LazyDict(a=1))\n",
        )
        source = "def value():\n    return {result}\n"
        path = self.write("hr_unrelated_function.py", source.format(result=1))
        lazy = self.load("hr_unrelated_lazy")
        module = self.load("hr_unrelated_function")

        self.write("hr_unrelated_function.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_unrelated_function"])
        self.assertEqual(module.value(), 2)
        self.assertEqual(lazy.CALLS, [])

    def test_classes_with_an_unhashable_metaclass_reload_and_report(self) -> None:
        source = "class Meta(type):\n    __hash__ = None\n\nclass View(metaclass=Meta):\n    def value(self):\n        return {result}\n"
        path = self.write("hr_unrelated_unhashable.py", source.format(result=1))
        module = self.load("hr_unrelated_unhashable")
        view, instance = module.View, module.View()

        for result in (2, 3):
            self.write("hr_unrelated_unhashable.py", source.format(result=result))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_unrelated_unhashable"])
            self.assertIs(module.View, view)
            self.assertEqual(instance.value(), result)


class ForeignFactoryTests(HotReloadTestCase):
    def test_unreal_types_made_by_another_modules_factory_keep_identity(self) -> None:
        self.write(
            "hr_foreign_builder.py",
            """
            import ue

            def make(version):
                @ue.uclass()
                class ForeignActor(ue.WrapperBase):
                    @ue.ufunction(Ret=int)
                    def Value(self):
                        return version

                @ue.uenum()
                class ForeignState(ue.EnumBase):
                    One = ue.uvalue(1)

                return ForeignActor, ForeignState
            """,
        )
        source = "from hr_foreign_builder import make\n\nActor, State = make({version})\n\ndef unrelated():\n    return {result}\n{tail}\n"
        path = self.write("hr_foreign_caller.py", source.format(version=1, result=10, tail=""))
        self.load("hr_foreign_builder")
        module = self.load("hr_foreign_caller")
        actor, state = module.Actor, module.State
        instance = actor()

        self.write("hr_foreign_caller.py", source.format(version=1, result=11, tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_foreign_caller"])
        self.assertEqual((module.Actor, module.State), (actor, state))
        self.assertIs(_fake_types["ForeignActor"], actor)
        self.assertIs(_fake_types["ForeignState"], state)
        self.assertEqual(instance.Value(), 1)

        self.write("hr_foreign_caller.py", source.format(version=2, result=12, tail="raise ValueError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_foreign_caller", report.failed)
        self.assertIs(_fake_types["ForeignActor"], actor)
        self.assertEqual(instance.Value(), 1)

        self.write("hr_foreign_caller.py", source.format(version=3, result=13, tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_foreign_caller"])
        self.assertIs(module.Actor, actor)
        self.assertEqual(instance.Value(), 3)


class ObjectAttributeTests(HotReloadTestCase):
    REGISTRY = """
        class Registry:
            def __init__(self):
                self.handler_class = None
                self.callback = None

        registry = Registry()
    """

    GAME = """
        import hr_attr_registry

        class Handler:
            def run(self):
                return {result}

        def on_event():
            return {result}

        hr_attr_registry.registry.handler_class = Handler
        hr_attr_registry.registry.callback = on_event
        {tail}
    """

    def test_object_attributes_assigned_while_reloading_refer_to_kept_objects(self) -> None:
        self.write("hr_attr_registry.py", self.REGISTRY)
        path = self.write("hr_attr_game.py", self.GAME.format(result=1, tail=""))
        registry = self.load("hr_attr_registry").registry
        module = self.load("hr_attr_game")
        handler, on_event = module.Handler, module.on_event
        instance = handler()

        self.write("hr_attr_game.py", self.GAME.format(result=2, tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_attr_game"])
        self.assertIs(registry.handler_class, handler)
        self.assertIs(registry.callback, on_event)
        self.assertIsInstance(instance, registry.handler_class)
        self.assertEqual((registry.handler_class().run(), registry.callback()), (2, 2))

    def test_failed_reload_restores_object_attributes(self) -> None:
        self.write("hr_attr_registry.py", self.REGISTRY)
        path = self.write("hr_attr_game.py", self.GAME.format(result=1, tail=""))
        registry = self.load("hr_attr_registry").registry
        module = self.load("hr_attr_game")
        handler, on_event = module.Handler, module.on_event

        self.write("hr_attr_game.py", self.GAME.format(result=2, tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_attr_game", report.failed)
        self.assertIs(registry.handler_class, handler)
        self.assertIs(registry.callback, on_event)
        self.assertEqual((registry.handler_class().run(), registry.callback()), (1, 1))

    def test_rows_of_a_use_new_table_refer_to_kept_enum_members(self) -> None:
        source = """
            import enum
            from dataclasses import dataclass

            class Kind(enum.Enum):
                SLIME = 1
                BAT = 2

            @dataclass
            class Spawn:
                kind: Kind
                count: int

            SPAWN_TABLE = [Spawn(Kind.SLIME, {count}), Spawn(Kind.BAT, 1)]
            __reload_use_new__ = ("SPAWN_TABLE",)

            def count_slimes():
                return sum(row.count for row in SPAWN_TABLE if row.kind is Kind.SLIME)
        """
        path = self.write("hr_attr_table.py", source.format(count=3))
        module = self.load("hr_attr_table")
        slime = module.Kind.SLIME

        self.write("hr_attr_table.py", source.format(count=5))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_attr_table"])
        self.assertIs(module.SPAWN_TABLE[0].kind, slime)
        self.assertEqual(module.count_slimes(), 5)

    def test_attributes_of_container_subclasses_and_slotted_bases_are_followed(self) -> None:
        self.write(
            "hr_attr_holders.py",
            """
            class Table(dict):
                pass

            class Queue(list):
                pass

            class Slotted:
                __slots__ = ("slot",)

            class Mixed(Slotted):
                pass

            table, queue, mixed = Table(), Queue(), Mixed()
            """,
        )
        source = """
            import hr_attr_holders as holders

            class Screen:
                version = {version}

            holders.table.default = Screen
            holders.queue.default = Screen
            holders.mixed.default = Screen
            holders.mixed.slot = Screen
        """
        path = self.write("hr_attr_screens.py", source.format(version=1))
        holders = self.load("hr_attr_holders")
        screen = self.load("hr_attr_screens").Screen

        self.write("hr_attr_screens.py", source.format(version=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_attr_screens"])
        self.assertIs(holders.table.default, screen)
        self.assertIs(holders.queue.default, screen)
        self.assertIs(holders.mixed.default, screen)
        self.assertIs(holders.mixed.slot, screen)


class RobustnessTests(HotReloadTestCase):
    def test_reload_leaves_the_garbage_collector_as_it_was(self) -> None:
        # The reloader holds the collector off while it updates a module.
        source = "class Manager:\n    pass\n\nmanager = Manager()\nVALUE = {value}\n{tail}"
        path = self.write("hr_robust_collector.py", source.format(value=0, tail=""))
        self.load("hr_robust_collector")
        self.addCleanup(gc.enable)

        states: list[tuple[bool, bool]] = []
        for value, tail in ((1, ""), (2, "raise RuntimeError('boom')\n")):
            for collecting in (True, False):
                self.write("hr_robust_collector.py", source.format(value=value * 10 + collecting, tail=tail))
                gc.enable() if collecting else gc.disable()
                report = self.reload_files(path)
                states.append((bool(report.failed), gc.isenabled()))

        self.assertEqual(states, [(False, True), (False, False), (True, True), (True, False)])

    def test_partial_holding_a_reloaded_function_follows_the_kept_function(self) -> None:
        self.write("hr_partial_bus.py", "callbacks = []\n")
        source = """
            import functools
            import hr_partial_bus

            def impl(kind):
                return kind + "{suffix}"

            on_click = functools.partial(impl, "click")
            hr_partial_bus.callbacks[:] = [functools.partial(impl, "drag")]
        """
        path = self.write("hr_partial.py", source.format(suffix=""))
        bus = self.load("hr_partial_bus")
        module = self.load("hr_partial")
        impl = module.impl

        self.write("hr_partial.py", source.format(suffix="!"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_partial"])
        self.assertEqual(self.warnings, [])
        self.assertIs(module.on_click.func, impl)
        self.assertIs(bus.callbacks[0].func, impl)
        self.assertEqual((module.on_click(), bus.callbacks[0]()), ("click!", "drag!"))

    def test_globals_of_types_without_an_attribute_dictionary_do_not_fail_the_reload(self) -> None:
        self.write("hr_typing_registry.py", "variables = []\n")
        source = """
            import typing
            import hr_typing_registry

            T = typing.TypeVar("T")
            P = typing.ParamSpec("P")
            Handler = typing.Callable[[T], None]
            hr_typing_registry.variables.append(T)

            class Box(typing.Generic[T]):
                def get(self, value: T) -> T:
                    return {result}

            def call(function: typing.Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
                return function(*args, **kwargs)
        """
        path = self.write("hr_typing.py", source.format(result="value"))
        registry = self.load("hr_typing_registry")
        module = self.load("hr_typing")
        variable, box = module.T, module.Box[int]()

        for result in ("[value]", "(value,)"):
            self.write("hr_typing.py", source.format(result=result))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_typing"])
            self.assertEqual(self.warnings, [])
            self.assertIs(module.T, variable)
            self.assertEqual(registry.variables, [variable])
        self.assertEqual(box.get(1), (1,))

    def test_global_whose_getattr_raises_does_not_fail_the_reload(self) -> None:
        source = """
            CALLS = []

            class Settings:
                def __init__(self):
                    self._data = {{"volume": 3}}

                def __getattr__(self, name):
                    CALLS.append(name)
                    return self._data[name]

            settings = Settings()

            def volume():
                return settings._data["volume"] + {extra}
        """
        path = self.write("hr_getattr.py", source.format(extra=0))
        module = self.load("hr_getattr")

        self.write("hr_getattr.py", source.format(extra=1))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_getattr"])
        self.assertEqual(module.volume(), 4)
        self.assertEqual(module.CALLS, [])

    def test_system_exit_in_the_module_body_keeps_the_previous_module(self) -> None:
        path = self.write("hr_exit.py", "def value():\n    return 1\n")
        module = self.load("hr_exit")

        self.write("hr_exit.py", "def value():\n    return 2\n\nLEAKED = True\nraise SystemExit(3)\n")
        report = self.reload_files(path)

        self.assertIn("SystemExit", report.failed["hr_exit"])
        self.assertEqual(module.value(), 1)
        self.assertFalse(hasattr(module, "LEAKED"))

    def test_system_exit_in_a_reload_hook_is_reported(self) -> None:
        source = "def value():\n    return {result}\n\ndef __before_reload__():\n    raise SystemExit(3)\n"
        path = self.write("hr_exit_hook.py", source.format(result=1))
        module = self.load("hr_exit_hook")

        self.write("hr_exit_hook.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertIn("SystemExit", report.failed["hr_exit_hook"])
        self.assertEqual(module.value(), 1)

    def test_annotations_follow_the_reloaded_function(self) -> None:
        path = self.write("hr_annotations.py", "def scale(x: int) -> int:\n    return x\n")
        module = self.load("hr_annotations")
        scale = module.scale

        self.write("hr_annotations.py", "def scale(x: str, factor: float = 1.0) -> str:\n    return x\n")
        self.reload_files(path)

        self.assertIs(module.scale, scale)
        self.assertEqual(scale.__annotations__, {"x": str, "factor": float, "return": str})

    @unittest.skipUnless(sys.version_info >= (3, 14), "annotations are computed on demand since Python 3.14")
    def test_annotations_that_cannot_be_computed_do_not_fail_the_reload(self) -> None:
        source = """
            class Base:
                def scale(self, x: Missing = 1) -> AlsoMissing:
                    return x

            class Child(Base):
                def scale(self, x: Missing = 1) -> AlsoMissing:
                    return {body}
        """
        path = self.write("hr_annotations_lazy.py", source.format(body="x"))
        module = self.load("hr_annotations_lazy")
        child = module.Child()

        for body, expected in (("x + 1", 2), ("super().scale(x) + 10", 11)):
            self.write("hr_annotations_lazy.py", source.format(body=body))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_annotations_lazy"])
            self.assertEqual(child.scale(), expected)

    def test_annotations_of_a_failed_reload_are_restored(self) -> None:
        source = """
            class Meta(type):
                def __setattr__(cls, name, value):
                    if name == "blocked":
                        raise RuntimeError("refused")
                    super().__setattr__(name, value)

            def scale(x: {annotation}) -> int:
                return 1

            class Late(metaclass=Meta):
                {member}
        """
        path = self.write("hr_annotations_undo.py", source.format(annotation="int", member="pass"))
        module = self.load("hr_annotations_undo")

        self.write("hr_annotations_undo.py", source.format(annotation="str", member="blocked = 1"))
        report = self.reload_files(path)

        self.assertIn("hr_annotations_undo", report.failed)
        self.assertEqual(module.scale.__annotations__, {"x": int, "return": int})


class ReshapedDefinitionTests(HotReloadTestCase):
    def test_coroutine_and_generator_functions_keep_their_kind_when_their_closure_changes(self) -> None:
        source = """
            class Base:
                def value(self):
                    return 10

            class Child(Base):
                async def fetch(self):
                    return {value}

                def items(self):
                    yield {value}
        """
        path = self.write("hr_reshaped_kinds.py", source.format(value="1"))
        module = self.load("hr_reshaped_kinds")
        child = module.Child()
        fetch, items = module.Child.__dict__["fetch"], module.Child.__dict__["items"]

        self.write("hr_reshaped_kinds.py", source.format(value="super().value()"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_kinds"])
        self.assertIs(module.Child.__dict__["fetch"], fetch)
        self.assertTrue(inspect.iscoroutinefunction(fetch))
        self.assertTrue(inspect.isgeneratorfunction(items))
        coroutine = child.fetch()
        with self.assertRaises(StopIteration) as stopped:
            coroutine.send(None)
        self.assertEqual(stopped.exception.value, 10)
        self.assertEqual(list(child.items()), [10])

    def test_async_generator_whose_closure_changed_rejects_the_reload(self) -> None:
        source = "class Base:\n    value = 1\n\nclass Child(Base):\n    async def items(self):\n        yield {value}\n"
        path = self.write("hr_reshaped_async_generator.py", source.format(value="1"))
        self.load("hr_reshaped_async_generator")

        self.write("hr_reshaped_async_generator.py", source.format(value="super().value"))
        report = self.reload_files(path)

        self.assertIn("Child.items uses different closure variables", report.rejected["hr_reshaped_async_generator"])

    def test_method_that_changes_between_static_class_and_instance_method_is_updated(self) -> None:
        source = "class Tool:\n{decorator}    def make({args}):\n        return {result}\n"
        path = self.write("hr_reshaped_method.py", source.format(decorator="    @staticmethod\n", args="", result=1))
        module = self.load("hr_reshaped_method")
        tool_class = module.Tool
        function = module.Tool.__dict__["make"].__func__

        self.write("hr_reshaped_method.py", source.format(decorator="", args="self", result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_method"])
        self.assertIs(module.Tool, tool_class)
        self.assertIs(module.Tool.__dict__["make"], function)
        self.assertEqual(module.Tool().make(), 2)

        self.write("hr_reshaped_method.py", source.format(decorator="    @classmethod\n", args="cls", result="cls.__name__"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_method"])
        self.assertIs(module.Tool.__dict__["make"].__func__, function)
        self.assertEqual(module.Tool.make(), "Tool")

    def test_method_that_becomes_a_property_and_back_is_updated(self) -> None:
        source = "class Box:\n{decorator}    def size(self):\n        return {result}\n"
        path = self.write("hr_reshaped_property.py", source.format(decorator="", result=1))
        module = self.load("hr_reshaped_property")
        box, function = module.Box(), module.Box.__dict__["size"]

        self.write("hr_reshaped_property.py", source.format(decorator="    @property\n", result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_property"])
        self.assertIs(module.Box.__dict__["size"].fget, function)
        self.assertEqual(box.size, 2)

        self.write("hr_reshaped_property.py", source.format(decorator="", result=3))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_property"])
        self.assertIs(module.Box.__dict__["size"], function)
        self.assertEqual(box.size(), 3)

    def test_function_that_gains_a_cache_serves_its_previous_holders(self) -> None:
        source = "import functools\n\nCALLS = []\n\n{decorator}def load(key):\n    CALLS.append(key)\n    return key * {factor}\n"
        path = self.write("hr_reshaped_cache.py", source.format(decorator="", factor=1))
        self.write("hr_reshaped_cache_user.py", "from hr_reshaped_cache import load\n")
        module = self.load("hr_reshaped_cache")
        user = self.load("hr_reshaped_cache_user")
        held = user.load

        self.write("hr_reshaped_cache.py", source.format(decorator="@functools.lru_cache\n", factor=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_cache"])
        self.assertEqual((held("a"), module.load("a")), ("aa", "aa"))
        self.assertEqual(module.CALLS, ["a"])
        self.assertTrue(callable(module.load.cache_clear))

        self.write("hr_reshaped_cache.py", source.format(decorator="@functools.lru_cache\n", factor=3))
        self.reload_files(path)

        self.assertEqual((held("b"), module.load("b")), ("bbb", "bbb"))

        self.write("hr_reshaped_cache.py", source.format(decorator="", factor=4))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_cache"])
        self.assertEqual((held("c"), module.load("c")), ("cccc", "cccc"))
        self.assertEqual(module.CALLS[-2:], ["c", "c"])

    def test_wrapped_function_keeps_following_the_file_after_its_wrapper_changed_shape(self) -> None:
        source = """
            import functools

            def logged(function):
                {setup}
                @functools.wraps(function)
                def wrapper(*args, **kwargs):
                    return {call}
                return wrapper

            @logged
            def work(x):
                return x + {add}
        """
        plain = dict(setup="pass", call="function(*args, **kwargs)")
        tagged = dict(setup="tag = 't'", call="(tag, function(*args, **kwargs))")
        path = self.write("hr_reshaped_wrapped.py", source.format(add=1, **plain))
        module = self.load("hr_reshaped_wrapped")
        work, raw = module.work, module.work.__wrapped__

        for add, shape, expected in ((10, tagged, ("t", 11)), (100, tagged, ("t", 101)), (5, plain, 6)):
            self.write("hr_reshaped_wrapped.py", source.format(add=add, **shape))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_reshaped_wrapped"])
            self.assertIs(module.work, work)
            self.assertIs(work.__wrapped__, raw)
            self.assertEqual((work(1), raw(1)), (expected, 1 + add))
            self.assertEqual(str(inspect.signature(work)), "(x)")

    def test_function_that_passes_its_calls_on_describes_its_parameters(self) -> None:
        source = "class Base:\n    def go(self, a, b=2):\n        return a\n\nclass Child(Base):\n    def go(self, a, b=3, *, c=4):\n        return {body}\n"
        path = self.write("hr_reshaped_spec.py", source.format(body="a"))
        module = self.load("hr_reshaped_spec")
        method = module.Child.__dict__["go"]

        self.write("hr_reshaped_spec.py", source.format(body="super().go(a, b) + c"))
        self.reload_files(path)

        spec = inspect.getfullargspec(method)
        self.assertEqual((spec.args, spec.defaults, spec.kwonlyargs, spec.kwonlydefaults), (["self", "a", "b"], (3,), ["c"], {"c": 4}))
        self.assertEqual(module.Child().go(1), 5)

    def test_importers_follow_a_function_that_loses_its_cache(self) -> None:
        source = "import functools\n\n{decorator}def price(x):\n    return x + {add}\n"
        cached = "@functools.lru_cache(maxsize=None)\n"
        path = self.write("hr_reshaped_uncached.py", source.format(decorator=cached, add=1))
        self.write("hr_reshaped_uncached_user.py", "from hr_reshaped_uncached import price\n")
        module = self.load("hr_reshaped_uncached")
        user = self.load("hr_reshaped_uncached_user")
        self.assertEqual(user.price(1), 2)

        for add in (100, 1000):
            self.write("hr_reshaped_uncached.py", source.format(decorator="", add=add))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_reshaped_uncached"])
            self.assertIs(user.price, module.price)
            self.assertEqual((user.price(1), user.price(2)), (1 + add, 2 + add))

        self.write("hr_reshaped_uncached.py", source.format(decorator=cached, add=5))
        self.reload_files(path)
        self.assertIs(user.price, module.price)
        self.assertEqual((user.price(1), module.price.cache_info().currsize), (6, 1))

    def test_dataclass_field_with_a_default_factory_is_added(self) -> None:
        source = "import dataclasses\n\n@dataclasses.dataclass\nclass Item:\n    name: str = 'x'\n{fields}"
        path = self.write("hr_reshaped_dataclass.py", source.format(fields=""))
        module = self.load("hr_reshaped_dataclass")
        item_class = module.Item

        self.write("hr_reshaped_dataclass.py", source.format(fields="    tags: list = dataclasses.field(default_factory=list)\n"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_dataclass"])
        self.assertIs(module.Item, item_class)
        self.assertEqual(module.Item().tags, [])
        self.assertEqual(module.Item("a", ["b"]), module.Item(name="a", tags=["b"]))

    def test_unreal_function_whose_closure_changed_runs_new_code_on_the_kept_type(self) -> None:
        source = """
            import ue

            @ue.uclass()
            class Actor(ue.WrapperBase):
                @ue.ufunction(Ret=str)
                def Describe(self):
                    return {body}
        """
        path = self.write("hr_reshaped_unreal.py", source.format(body='"actor"'))
        module = self.load("hr_reshaped_unreal")
        actor, instance = module.Actor, module.Actor()

        self.write("hr_reshaped_unreal.py", source.format(body='__class__.__name__ + "!"'))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_reshaped_unreal"])
        self.assertIs(module.Actor, actor)
        self.assertEqual(instance.Describe(), "Actor!")

    def test_failed_update_restores_a_function_whose_closure_changed(self) -> None:
        source = """
            class Meta(type):
                def __setattr__(cls, name, value):
                    if name == "blocked":
                        raise RuntimeError("refused")
                    super().__setattr__(name, value)

            class Base:
                def name(self):
                    return "base"

            class Child(Base):
                def name(self):
                    return {body}

            class Late(metaclass=Meta):
                {member}
        """
        path = self.write("hr_reshaped_undo.py", source.format(body='"child"', member="pass"))
        module = self.load("hr_reshaped_undo")
        instance, method = module.Child(), module.Child.__dict__["name"]

        self.write("hr_reshaped_undo.py", source.format(body='"child-" + super().name()', member="blocked = 1"))
        report = self.reload_files(path)

        self.assertIn("hr_reshaped_undo", report.failed)
        self.assertIs(module.Child.__dict__["name"], method)
        self.assertEqual(instance.name(), "child")
        self.assertEqual(str(inspect.signature(method)), "(self)")


class LiveClosureTests(HotReloadTestCase):
    SOURCE = """
        class Screen:
            def handler(self, step):
                def handle(value):
                    return value + step + {extra}
                return handle

            def doubler(self):
                return lambda value: value * {factor}

        def make(base):
            def inner():
                return {body}
            return inner
        {tail}
    """

    def test_closures_created_before_the_reload_run_new_code(self) -> None:
        path = self.write("hr_live.py", self.SOURCE.format(extra=0, factor=2, body="base", tail=""))
        module = self.load("hr_live")
        screen = module.Screen()
        handle, doubler, inner = screen.handler(1), screen.doubler(), module.make(5)

        self.write("hr_live.py", self.SOURCE.format(extra=100, factor=3, body="base * 2", tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_live"])
        self.assertEqual((handle(1), doubler(2), inner()), (102, 6, 10))

    def test_closure_whose_variables_changed_keeps_its_previous_code(self) -> None:
        path = self.write("hr_live_changed.py", self.SOURCE.format(extra=0, factor=2, body="base", tail=""))
        module = self.load("hr_live_changed")
        screen = module.Screen()
        handle = screen.handler(1)

        self.write("hr_live_changed.py", self.SOURCE.format(extra="len(str(self))", factor=2, body="base", tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_live_changed"])
        self.assertEqual(handle(1), 2)
        self.assertEqual(screen.handler(1)(1), 2 + len(str(screen)))

    def test_failed_reload_leaves_live_closures_alone(self) -> None:
        path = self.write("hr_live_failed.py", self.SOURCE.format(extra=0, factor=2, body="base", tail=""))
        module = self.load("hr_live_failed")
        handle, inner = module.Screen().handler(1), module.make(5)

        self.write("hr_live_failed.py", self.SOURCE.format(extra=100, factor=3, body="base * 2", tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_live_failed", report.failed)
        self.assertEqual((handle(1), inner()), (2, 5))


class EditedDataTests(HotReloadTestCase):
    def test_data_that_the_file_changed_takes_the_new_values(self) -> None:
        source = """
            def a():
                return "a"

            def b():
                return "b"

            COMMANDS = {commands}
            speed = {speed}
            MAX_HP = {max_hp}
            handlers = {handlers}
            _cache = {{}}
            counter = 0

            class Config:
                walk_speed = {speed}
                NAMES = {names}
                registry = []
        """
        before = dict(commands='{"a": a}', speed=600, max_hp=100, handlers="[a]", names='("x",)')
        after = dict(commands='{"a": a, "b": b}', speed=900, max_hp=120, handlers="[a, b]", names='("x", "y")')
        path = self.write("hr_edited.py", source.format(**before))
        module = self.load("hr_edited")
        module._cache["key"] = "kept"
        module.counter = 5
        module.Config.registry.append("kept")

        self.write("hr_edited.py", source.format(**after))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_edited"])
        self.assertEqual(module.COMMANDS, {"a": module.a, "b": module.b})
        self.assertEqual((module.speed, module.MAX_HP), (900, 120))
        self.assertEqual(module.handlers, [module.a, module.b])
        self.assertEqual((module.Config.walk_speed, module.Config.NAMES), (900, ("x", "y")))
        self.assertEqual((module._cache, module.counter, module.Config.registry), ({"key": "kept"}, 5, ["kept"]))
        self.assertEqual(self.warnings, [])
        changed = next(message for message in self.logs if "which the file changed" in message)
        for name in ("COMMANDS", "speed", "MAX_HP", "handlers", "Config.walk_speed", "Config.NAMES"):
            self.assertIn(name, changed)
        self.assertNotIn("_cache", changed)

    def test_data_that_depends_on_changed_data_takes_the_new_values(self) -> None:
        source = """
            SPEED = {speed}
            RUN_SPEED = SPEED * 2
            OTHER = 5
            _cache = {{}}

            class Config:
                limit = SPEED + 1
                other = 5
        """
        path = self.write("hr_edited_derived.py", source.format(speed=600))
        module = self.load("hr_edited_derived")
        module._cache["key"] = "kept"
        module.OTHER = 6
        module.Config.other = 6

        self.write("hr_edited_derived.py", source.format(speed=900))
        self.reload_files(path)

        self.assertEqual((module.SPEED, module.RUN_SPEED, module.Config.limit), (900, 1800, 901))
        self.assertEqual((module.OTHER, module.Config.other, module._cache), (6, 6, {"key": "kept"}))

    def test_import_that_gains_a_name_does_not_reset_data(self) -> None:
        source = "{imports}\n\nSEPARATORS = [os.sep]\nROOT = os.path.join('a', 'b')\n"
        path = self.write("hr_edited_imports.py", source.format(imports="import os"))
        module = self.load("hr_edited_imports")
        module.SEPARATORS.append("kept")
        module.ROOT = "set at runtime"

        self.write("hr_edited_imports.py", source.format(imports="import os, sys\nimport os.path\nfrom os import sep, linesep"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_edited_imports"])
        self.assertEqual((module.SEPARATORS, module.ROOT), ([os.sep, "kept"], "set at runtime"))
        self.assertIs(module.sys, sys)

    def test_unchanged_statement_keeps_the_value_set_at_runtime(self) -> None:
        source = "LIMIT = 1\nhook = None\n\ndef handler():\n    return {result}\n"
        path = self.write("hr_edited_state.py", source.format(result=1))
        module = self.load("hr_edited_state")
        module.LIMIT = 5
        module.hook = module.handler

        self.write("hr_edited_state.py", source.format(result=2))
        self.reload_files(path)

        self.assertEqual(module.LIMIT, 5)
        self.assertIs(module.hook, module.handler)
        self.assertEqual(module.hook(), 2)
        self.assertEqual(self.warnings, [])

    def test_name_that_the_file_now_assigns_data_to_takes_it(self) -> None:
        before = "def fast():\n    return 1\n\ndef timeout():\n    return 5\n\nalias = fast\n\nclass Tool:\n    def make(self):\n        return 1\n"
        after = "def fast():\n    return 1\n\ntimeout = 5\n\nalias = None\n\nclass Tool:\n    make = None\n"
        path = self.write("hr_edited_kind.py", before)
        module = self.load("hr_edited_kind")
        fast = module.fast

        self.write("hr_edited_kind.py", after)
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_edited_kind"])
        self.assertEqual((module.timeout, module.alias, module.Tool.make), (5, None, None))
        self.assertIs(module.fast, fast)

    def test_decorator_that_the_file_changed_replaces_the_object_it_made(self) -> None:
        self.write(
            "hr_edited_command.py",
            """
            class Command:
                def __init__(self, name):
                    self.name = name

                def __call__(self, function):
                    self.function = function
                    return self
            """,
        )
        source = "from hr_edited_command import Command\n\n@Command('{name}')\ndef spawn():\n    return {result}\n"
        path = self.write("hr_edited_decorated.py", source.format(name="spawn", result=1))
        self.load("hr_edited_command")
        module = self.load("hr_edited_decorated")
        command = module.spawn

        self.write("hr_edited_decorated.py", source.format(name="spawn", result=2))
        self.reload_files(path)

        self.assertIs(module.spawn, command)
        self.assertEqual((command.name, command.function()), ("spawn", 2))

        self.write("hr_edited_decorated.py", source.format(name="respawn", result=3))
        self.reload_files(path)

        self.assertIsNot(module.spawn, command)
        self.assertEqual((module.spawn.name, module.spawn.function()), ("respawn", 3))

    def test_singleton_that_the_file_changed_replaces_the_previous_one(self) -> None:
        self.write("hr_edited_bus.py", "handlers = []\n\nclass Holder:\n    def __init__(self):\n        self.manager = None\n\nholder = Holder()\n")
        source = """
            import hr_edited_bus

            class Manager:
                def __init__(self, step):
                    self.step = step
                    hr_edited_bus.handlers.append(self.on_tick)

                def on_tick(self):
                    return self.step

            manager = Manager({step})
            {tail}
        """
        path = self.write("hr_edited_singleton.py", source.format(step=1, tail=""))
        bus = self.load("hr_edited_bus")
        module = self.load("hr_edited_singleton")
        previous = module.manager
        bus.holder.manager = previous

        self.write("hr_edited_singleton.py", source.format(step=1, tail="raise RuntimeError('boom')"))
        self.reload_files(path)

        self.assertIs(module.manager, previous)
        self.assertIs(bus.holder.manager, previous)
        self.assertEqual([handler() for handler in bus.handlers], [1])

        self.write("hr_edited_singleton.py", source.format(step=2, tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_edited_singleton"])
        self.assertIsNot(module.manager, previous)
        self.assertIs(type(module.manager), module.Manager)
        self.assertIs(bus.holder.manager, module.manager)
        self.assertEqual([handler() for handler in bus.handlers], [2])
        self.assertIs(bus.handlers[0].__self__, module.manager)


class ImporterTests(HotReloadTestCase):
    def test_modules_that_import_changed_data_get_the_new_values(self) -> None:
        source = "SPEED = {speed}\nDEBUG = {debug}\nLIMIT = {limit}\n__reload_use_new__ = ('LIMIT',)\n"
        path = self.write("hr_importer_config/values.py", source.format(speed=600, debug=False, limit=1))
        self.write("hr_importer_config/__init__.py", "from .values import SPEED\n")
        self.write("hr_importer_user.py", "from hr_importer_config.values import SPEED, DEBUG, LIMIT\nfrom hr_importer_config.values import SPEED as S\n")
        self.write("hr_importer_package_user.py", "from hr_importer_config import SPEED\n")
        self.write("hr_importer_unrelated.py", "DEBUG = False\nSPEED = 600\n")
        self.module_names.append("hr_importer_config.values")
        package = self.load("hr_importer_config")
        user = self.load("hr_importer_user")
        package_user = self.load("hr_importer_package_user")
        unrelated = self.load("hr_importer_unrelated")
        unrelated.SPEED = user.SPEED

        self.write("hr_importer_config/values.py", source.format(speed=900, debug=True, limit=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_importer_config.values"])
        self.assertEqual((user.SPEED, user.DEBUG, user.LIMIT), (900, True, 2))
        self.assertEqual((package.SPEED, package_user.SPEED), (900, 900))
        self.assertEqual((unrelated.DEBUG, unrelated.SPEED), (False, 600))
        self.assertEqual(user.S, 600)

    def test_failed_update_leaves_importers_alone(self) -> None:
        source = """
            class Meta(type):
                def __setattr__(cls, name, value):
                    if name == "blocked":
                        raise RuntimeError("refused")
                    super().__setattr__(name, value)

            SPEED = {speed}

            class Late(metaclass=Meta):
                {member}
        """
        path = self.write("hr_importer_failed.py", source.format(speed=600, member="pass"))
        self.write("hr_importer_failed_user.py", "from hr_importer_failed import SPEED\n")
        module = self.load("hr_importer_failed")
        user = self.load("hr_importer_failed_user")

        self.write("hr_importer_failed.py", source.format(speed=900, member="blocked = 1"))
        report = self.reload_files(path)

        self.assertIn("hr_importer_failed", report.failed)
        self.assertEqual((module.SPEED, user.SPEED), (600, 600))


class ModifiedReloadTests(HotReloadTestCase):
    LOG = "calls = []\n"
    SOURCE = "import hr_modified_log\nhr_modified_log.calls.append('executed')\n\ndef value():\n    return {result}\n"

    def test_file_saved_without_changes_is_not_executed_again(self) -> None:
        self.write("hr_modified_log.py", self.LOG)
        path = self.write("hr_modified.py", self.SOURCE.format(result=1))
        log = self.load("hr_modified_log")
        module = self.load("hr_modified")

        path.write_bytes(path.read_bytes())
        report = self.reload_modified(path)

        self.assertEqual((report.reloaded, log.calls), ([], ["executed"]))

        self.write("hr_modified.py", self.SOURCE.format(result=2))
        report = self.reload_modified(path)

        self.assertEqual((report.reloaded, log.calls, module.value()), (["hr_modified"], ["executed"] * 2, 2))

        path.write_bytes(path.read_bytes())
        report = self.reload_modified(path)

        self.assertEqual((report.reloaded, log.calls), ([], ["executed"] * 2))

    def test_source_kept_for_the_next_reload_holds_few_tracked_objects(self) -> None:
        # A reload walks every object that the garbage collector tracks, so what stays behind for each of the
        # 200 functions and 50 classes of this module would slow down every later reload.
        functions = "".join(f"def function_{index}(value={index}):\n    return value\n\n" for index in range(200))
        classes = "".join(f"class Class{index}:\n    LIMIT = {index}\n\n    def method(self):\n        return self.LIMIT\n\n" for index in range(50))
        path = self.write("hr_modified_large.py", functions + classes + "TABLE = {'a': 1}\n")
        module = self.load("hr_modified_large")

        for value in (2, 3):
            self.write("hr_modified_large.py", functions + classes + f"TABLE = {{'a': {value}}}\n")
            report = self.reload_modified(path)

            self.assertEqual((report.reloaded, module.TABLE), (["hr_modified_large"], {"a": value}))
            self.assertLess(_tracked_object_count(ue_hotreload._source_records["hr_modified_large"]), 120)

    def test_module_whose_file_was_deleted_is_left_alone(self) -> None:
        self.write("hr_modified_log.py", self.LOG)
        path = self.write("hr_modified.py", self.SOURCE.format(result=1))
        self.load("hr_modified_log")
        module = self.load("hr_modified")

        path.unlink()
        reports = [self.reload_modified(path), ue_hotreload.reload_modified()]

        self.assertEqual([(report.reloaded, report.failed) for report in reports], [([], {})] * 2)
        self.assertEqual((module.value(), self.errors), (1, []))

    def test_reload_files_executes_an_unchanged_file_again(self) -> None:
        self.write("hr_modified_log.py", self.LOG)
        path = self.write("hr_modified.py", self.SOURCE.format(result=1))
        log = self.load("hr_modified_log")
        self.load("hr_modified")

        report = self.reload_files(path)

        self.assertEqual((report.reloaded, log.calls), (["hr_modified"], ["executed"] * 2))

    def test_reload_modified_without_paths_finds_the_changed_modules(self) -> None:
        self.write("hr_modified_log.py", self.LOG)
        self.write("hr_modified.py", self.SOURCE.format(result=1))
        self.write("hr_modified_other.py", "def value():\n    return 1\n")
        log = self.load("hr_modified_log")
        module = self.load("hr_modified")
        other = self.load("hr_modified_other")

        self.write("hr_modified_other.py", "def value():\n    return 2\n")
        report = ue_hotreload.reload_modified()

        self.assertEqual(report.reloaded, ["hr_modified_other"])
        self.assertEqual((other.value(), module.value(), log.calls), (2, 1, ["executed"]))

    def test_module_that_failed_because_of_its_dependency_is_tried_again(self) -> None:
        path_a = self.write("hr_modified_a.py", "def helper():\n    return 1\n")
        path_b = self.write("hr_modified_b.py", "from hr_modified_a import helper\n\ndef call():\n    return helper()\n")
        self.load("hr_modified_a")
        module_b = self.load("hr_modified_b")

        self.write("hr_modified_a.py", "def helper():\n    return 1\n\ndef new_helper()\n    return 2\n")
        self.write("hr_modified_b.py", "from hr_modified_a import new_helper\n\ndef call():\n    return new_helper()\n")
        report = self.reload_modified(path_a, path_b)

        self.assertEqual(sorted(report.failed), ["hr_modified_a", "hr_modified_b"])

        self.write("hr_modified_a.py", "def helper():\n    return 1\n\ndef new_helper():\n    return 2\n")
        report = self.reload_modified(path_a)

        self.assertEqual(report.reloaded, ["hr_modified_a", "hr_modified_b"])
        self.assertEqual(module_b.call(), 2)

        self.write("hr_modified_a.py", "def helper():\n    return 1\n\ndef new_helper():\n    return 3\n")
        report = self.reload_modified(path_a)

        self.assertEqual(report.reloaded, ["hr_modified_a"])
        self.assertEqual(module_b.call(), 3)

    def test_module_with_a_syntax_error_is_not_tried_again_until_it_changes(self) -> None:
        path_a = self.write("hr_modified_a.py", "def helper():\n    return 1\n")
        path_b = self.write("hr_modified_b.py", "from hr_modified_a import helper\n")
        self.load("hr_modified_a")
        self.load("hr_modified_b")

        self.write("hr_modified_b.py", "from hr_modified_a import helper\n\ndef broken(:\n    pass\n")
        report = self.reload_modified(path_b)

        self.assertIn("SyntaxError", report.failed["hr_modified_b"])
        self.assertIn("hr_modified_b.py", report.failed["hr_modified_b"])

        self.write("hr_modified_a.py", "def helper():\n    return 2\n")
        report = self.reload_modified(path_a)

        self.assertEqual((report.reloaded, report.failed), (["hr_modified_a"], {}))

    def test_syntax_error_does_not_run_the_reload_hooks(self) -> None:
        source = "CALLS = []\n\ndef __before_reload__():\n    CALLS.append('before')\n\ndef __after_reload__(state):\n    CALLS.append('after')\n{tail}"
        path = self.write("hr_modified_hooks.py", source.format(tail=""))
        module = self.load("hr_modified_hooks")

        self.write("hr_modified_hooks.py", source.format(tail="def broken(:\n    pass\n"))
        report = self.reload_files(path)

        self.assertIn("hr_modified_hooks", report.failed)
        self.assertEqual(module.CALLS, [])
        self.assertEqual(len(self.errors), 1)

    def test_error_that_only_the_compiler_finds_does_not_run_the_reload_hooks(self) -> None:
        source = "CALLS = []\n\ndef __before_reload__():\n    CALLS.append('before')\n\ndef __after_reload__(state):\n    CALLS.append('after')\n{tail}"
        path = self.write("hr_modified_hooks.py", source.format(tail=""))
        module = self.load("hr_modified_hooks")

        # The parser accepts a return statement anywhere.
        self.write("hr_modified_hooks.py", source.format(tail="return 1\n"))
        report = self.reload_files(path)

        self.assertIn("'return' outside function", report.failed["hr_modified_hooks"])
        self.assertEqual(module.CALLS, [])
        self.assertEqual(len(self.errors), 1)


class UntrackedSourceTests(HotReloadTestCase):
    TRACK_SOURCES = False

    def test_data_keeps_its_previous_value_on_the_first_reload_only(self) -> None:
        source = "LIMIT = {limit}\nspeed = {limit}\n_cache = {{}}\n"
        path = self.write("hr_untracked.py", source.format(limit=1))
        module = self.load("hr_untracked")
        module._cache["key"] = "kept"

        self.write("hr_untracked.py", source.format(limit=2))
        self.reload_files(path)

        self.assertEqual((module.LIMIT, module.speed, module._cache), (1, 1, {"key": "kept"}))
        self.assertEqual(len(self.warnings), 1)
        self.assertIn("LIMIT", self.warnings[0])

        self.write("hr_untracked.py", source.format(limit=3))
        self.reload_files(path)

        self.assertEqual((module.LIMIT, module.speed, module._cache), (3, 3, {"key": "kept"}))

    def test_modules_loaded_before_tracking_started_are_tracked(self) -> None:
        source = "LIMIT = {limit}\n"
        path = self.write("hr_untracked_early.py", source.format(limit=1))
        module = self.load("hr_untracked_early")

        ue_hotreload.track_sources([str(self.root)])
        self.write("hr_untracked_early.py", source.format(limit=2))
        self.reload_files(path)

        self.assertEqual(module.LIMIT, 2)

    def test_modules_outside_the_tracked_directories_are_not_tracked(self) -> None:
        ue_hotreload.track_sources([str(self.root / "elsewhere")])
        source = "LIMIT = {limit}\n"
        path = self.write("hr_untracked_outside.py", source.format(limit=1))
        module = self.load("hr_untracked_outside")

        self.write("hr_untracked_outside.py", source.format(limit=2))
        self.reload_files(path)

        self.assertEqual(module.LIMIT, 1)


class LookedUpObjectTests(HotReloadTestCase):
    LEVELS = """
        class Level:
            def __init__(self, name):
                self.name = name

        LEVELS = [Level("a"), Level("b")]
        BY_NAME = {level.name: level for level in LEVELS}
        EASY = {"hp": 100}
        HARD = {"hp": 50}
        index = 0

        def current():
            return LEVELS[index]
    """

    def check_levels(self, levels: Any) -> None:
        self.assertEqual([level.name for level in levels.LEVELS], ["a", "b"])
        self.assertEqual({name: level.name for name, level in levels.BY_NAME.items()}, {"a": "a", "b": "b"})
        self.assertEqual((levels.EASY, levels.HARD), ({"hp": 100}, {"hp": 50}))

    def test_object_that_a_global_looks_up_stays_what_it_is(self) -> None:
        self.write("hr_lookup_levels.py", self.LEVELS)
        source = "import hr_lookup_levels\n\nlevel = hr_lookup_levels.current()\nprofile = hr_lookup_levels.{profile}\n\ndef draw():\n    return {result}\n{tail}"
        path = self.write("hr_lookup_hud.py", source.format(profile="EASY", result=1, tail=""))
        levels = self.load("hr_lookup_levels")
        module = self.load("hr_lookup_hud")
        levels.index = 1

        self.write("hr_lookup_hud.py", source.format(profile="EASY", result=2, tail=""))
        report = self.reload_files(path)

        self.assertEqual((report.reloaded, module.draw()), (["hr_lookup_hud"], 2))
        self.check_levels(levels)

        self.write("hr_lookup_hud.py", source.format(profile="EASY", result=3, tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_lookup_hud", report.failed)
        self.check_levels(levels)

        self.write("hr_lookup_hud.py", source.format(profile="HARD", result=4, tail=""))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_lookup_hud"])
        self.assertIs(module.profile, levels.HARD)
        self.check_levels(levels)

    def test_alias_keeps_what_the_running_program_bound_it_to(self) -> None:
        source = """
            DEFAULT_SETTINGS = {{"volume": 5}}
            settings = DEFAULT_SETTINGS

            def fast():
                return "fast"

            def slow():
                return "slow"

            handler = fast

            class Screen:
                def open(self):
                    return {result}

                def close(self):
                    return {result}

                toggle = open
        """
        path = self.write("hr_lookup_alias.py", source.format(result=1))
        module = self.load("hr_lookup_alias")
        module.settings = {"volume": 9}
        module.handler = module.slow
        module.Screen.toggle = module.Screen.close

        self.write("hr_lookup_alias.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_lookup_alias"])
        self.assertEqual(module.settings, {"volume": 9})
        self.assertIs(module.handler, module.slow)
        self.assertIs(module.Screen.toggle, module.Screen.close)

        self.write("hr_lookup_alias.py", source.format(result=3).replace("handler = fast", "handler = slow").replace("settings = DEFAULT_SETTINGS", "settings = dict(DEFAULT_SETTINGS)"))
        module.handler = module.fast
        self.reload_files(path)

        self.assertIs(module.handler, module.slow)
        self.assertEqual(module.settings, {"volume": 5})

    def test_functions_set_at_runtime_on_a_kept_object_keep_their_code(self) -> None:
        source = """
            class Slot:
                def __init__(self, function):
                    self.function = function

            OTHER = lambda: "other"
            slot = Slot(lambda: "default")

            def install():
                slot.function = OTHER

            def unrelated():
                return {result}
        """
        path = self.write("hr_lookup_slot.py", source.format(result=1))
        module = self.load("hr_lookup_slot")
        slot = module.slot
        module.install()

        self.write("hr_lookup_slot.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual((report.reloaded, module.unrelated()), (["hr_lookup_slot"], 2))
        self.assertIs(module.slot, slot)
        self.assertEqual((module.slot.function(), module.OTHER()), ("other", "other"))


class EditedBlockTests(HotReloadTestCase):
    def test_data_in_a_block_keeps_its_state_when_a_function_of_the_block_changes(self) -> None:
        source = """
            import sys

            if sys.version_info >= (3, 0):
                _stats = {{}}

                def record(name):
                    _stats[name] = _stats.get(name, 0) + {step}
                    return _stats[name]

                class Walker:
                    speed = {speed}
                    registry = []

            def unrelated():
                return {step}
        """
        path = self.write("hr_block.py", source.format(step=1, speed=1))
        module = self.load("hr_block")
        module.record("x")
        module.Walker.registry.append("kept")

        self.write("hr_block.py", source.format(step=2, speed=1))
        self.reload_files(path)

        self.assertEqual((module._stats, module.record("x"), module.Walker.registry), ({"x": 3}, 3, ["kept"]))

        self.write("hr_block.py", source.format(step=2, speed=5))
        self.reload_files(path)

        self.assertEqual((module.Walker.speed, module._stats, module.Walker.registry), (5, {"x": 3}, ["kept"]))

    def test_names_of_comprehensions_and_lambdas_are_not_the_globals_of_that_name(self) -> None:
        source = """
            EVENTS = ("start", "stop")
            name = {name!r}
            value = {name!r}
            _handlers = {{name: [] for name in EVENTS}}
            _keys = sorted(EVENTS, key=lambda value: value)
            _tagged = [name + "!" for _ in EVENTS]
        """
        path = self.write("hr_block_scopes.py", source.format(name="one"))
        module = self.load("hr_block_scopes")
        module._handlers["start"].append("callback")
        module._keys.append("kept")

        self.write("hr_block_scopes.py", source.format(name="two"))
        self.reload_files(path)

        self.assertEqual((module.name, module._tagged), ("two", ["two!", "two!"]))
        self.assertEqual(module._handlers, {"start": ["callback"], "stop": []})
        self.assertEqual(module._keys, ["start", "stop", "kept"])

    def test_statements_that_fill_a_global_belong_to_its_definition(self) -> None:
        source = """
            TABLE = {{}}
            TABLE["hp"] = {hp}
            ROUTES = []
            ROUTES.append("/a")
            {extra}
            _cache = {{}}

            class Settings:
                pass

            settings = Settings()
            settings.volume = {hp}
        """
        path = self.write("hr_block_filled.py", source.format(hp=100, extra=""))
        module = self.load("hr_block_filled")
        module._cache["key"] = "kept"
        module.TABLE["runtime"] = True

        self.write("hr_block_filled.py", source.format(hp=120, extra='ROUTES.append("/b")'))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_block_filled"])
        self.assertEqual((module.TABLE, module.ROUTES, module.settings.volume), ({"hp": 120}, ["/a", "/b"], 120))
        self.assertEqual(module._cache, {"key": "kept"})

    def test_definitions_that_the_file_adds_are_registered_in_the_kept_registries_of_the_module(self) -> None:
        source = """
            HANDLERS = {{}}
            ORDER = []
            SUBCLASSES = set()
            FREE_IDS = [1, 2, 3]

            def handler(name):
                def register(function):
                    HANDLERS[name] = function
                    ORDER.append(function)
                    return function
                return register

            class Base:
                def __init_subclass__(cls, **kwargs):
                    super().__init_subclass__(**kwargs)
                    SUBCLASSES.add(cls)

            class First(Base):
                pass

            @handler("a")
            def on_a():
                return "a{suffix}"
            {extra}
        """
        added = """
            class Second(Base):
                pass

            @handler("b")
            def on_b():
                return "b"
        """
        path = self.write("hr_block_registry.py", source.format(suffix="", extra=""))
        module = self.load("hr_block_registry")
        handlers, on_a = module.HANDLERS, module.on_a
        module.HANDLERS["runtime"] = on_a
        module.FREE_IDS.remove(1)

        self.write("hr_block_registry.py", source.format(suffix="!", extra=added))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_block_registry"])
        self.assertIs(module.HANDLERS, handlers)
        self.assertEqual(module.HANDLERS, {"a": on_a, "runtime": on_a, "b": module.on_b})
        self.assertEqual(module.ORDER, [on_a, module.on_b])
        self.assertEqual(module.SUBCLASSES, {module.First, module.Second})
        self.assertEqual((module.FREE_IDS, on_a()), ([2, 3], "a!"))

        self.write("hr_block_registry.py", source.format(suffix="?", extra=added))
        self.reload_files(path)

        self.assertEqual(module.HANDLERS, {"a": on_a, "runtime": on_a, "b": module.on_b})
        self.assertEqual((module.ORDER, len(module.SUBCLASSES)), ([on_a, module.on_b], 2))


class GeneratedClassTests(HotReloadTestCase):
    def test_dunder_class_attributes_take_the_reloaded_values(self) -> None:
        source = """
            class Point:
                __match_args__ = {match_args}
                __schema__ = {{"version": {version}}}
                registry = []
        """
        path = self.write("hr_dunder.py", source.format(match_args='("x",)', version=1))
        module = self.load("hr_dunder")
        module.Point.registry.append("kept")

        self.write("hr_dunder.py", source.format(match_args='("x", "y")', version=2))
        self.reload_files(path)

        self.assertEqual(module.Point.__match_args__, ("x", "y"))
        self.assertEqual(module.Point.__schema__, {"version": 2})
        self.assertEqual(module.Point.registry, ["kept"])

    def test_named_tuple_whose_fields_changed_rejects_the_reload(self) -> None:
        source = "from typing import NamedTuple\n\nclass Hit(NamedTuple):\n{fields}\n"
        path = self.write("hr_named_tuple.py", source.format(fields="    actor: str\n    damage: int"))
        module = self.load("hr_named_tuple")
        hit_class = module.Hit

        self.write("hr_named_tuple.py", source.format(fields="    damage: int\n    actor: str"))
        report = self.reload_files(path)

        self.assertEqual(report.rejected, {"hr_named_tuple": "class Hit: its fields changed"})
        self.assertIs(module.Hit, hit_class)
        self.assertEqual(module.Hit("orc", 5)._asdict(), {"actor": "orc", "damage": 5})

    def test_named_tuple_with_the_same_fields_takes_new_defaults(self) -> None:
        source = "from typing import NamedTuple\n\nclass Hit(NamedTuple):\n    actor: str\n    damage: int = {damage}\n"
        path = self.write("hr_named_tuple_defaults.py", source.format(damage=1))
        module = self.load("hr_named_tuple_defaults")
        hit_class = module.Hit

        self.write("hr_named_tuple_defaults.py", source.format(damage=7))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_named_tuple_defaults"])
        self.assertIs(module.Hit, hit_class)
        self.assertEqual(module.Hit("orc").damage, 7)
        self.assertEqual(module.Hit._field_defaults, {"damage": 7})

    def test_dataclass_fields_follow_the_reloaded_class(self) -> None:
        source = "import dataclasses\n\n@dataclasses.dataclass\nclass Item:\n    name: str = 'x'\n{fields}"
        path = self.write("hr_dataclass.py", source.format(fields=""))
        module = self.load("hr_dataclass")
        item_class, item = module.Item, module.Item()

        self.write("hr_dataclass.py", source.format(fields="    count: int = 3\n"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_dataclass"])
        self.assertIs(module.Item, item_class)
        self.assertEqual([field.name for field in dataclasses.fields(module.Item)], ["name", "count"])
        self.assertEqual(module.Item.__match_args__, ("name", "count"))
        self.assertEqual(item.count, 3)
        self.assertEqual(module.Item(), module.Item("x", 3))


class WrappedFunctionTests(HotReloadTestCase):
    DECORATOR = """
        class Command:
            def __init__(self, function):
                self.function = function

            def __call__(self, *args):
                return self.function(*args)
    """

    def test_function_behind_a_decorator_object_runs_new_code(self) -> None:
        self.write("hr_command.py", self.DECORATOR)
        source = """
            from hr_command import Command

            @Command
            def spawn():
                return {result}

            class Actor:
                @Command
                def act():
                    return {result}
        """
        path = self.write("hr_command_user.py", source.format(result=1))
        self.load("hr_command")
        module = self.load("hr_command_user")
        spawn, act = module.spawn, module.Actor.act

        self.write("hr_command_user.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_command_user"])
        self.assertIs(module.spawn, spawn)
        self.assertIs(module.Actor.act, act)
        self.assertEqual((spawn(), act()), (2, 2))

    def test_functions_behind_a_decorator_object_with_several_functions_run_new_code(self) -> None:
        self.write(
            "hr_accessor.py",
            """
            class Accessor:
                def __init__(self, getter):
                    self.getter = getter
                    self.setter = None
                    self.by_name = {}

                def set(self, function):
                    self.setter = function
                    self.by_name["set"] = function
                    return self
            """,
        )
        source = """
            from hr_accessor import Accessor

            @Accessor
            def value():
                return {get}

            @value.set
            def value(new):
                return {set}

            registry = [value]
        """
        path = self.write("hr_accessor_user.py", source.format(get=1, set="new"))
        self.load("hr_accessor")
        module = self.load("hr_accessor_user")
        accessor = module.value

        self.write("hr_accessor_user.py", source.format(get=2, set="new * 2"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_accessor_user"])
        self.assertIs(module.value, accessor)
        self.assertEqual((accessor.getter(), accessor.setter(3), accessor.by_name["set"](3)), (2, 6, 6))

    def test_decorator_object_that_binds_like_a_method_is_kept(self) -> None:
        self.write(
            "hr_binding_command.py",
            """
            import types

            class command:
                def __init__(self, function):
                    self.function = function

                def __get__(self, instance, owner=None):
                    return self if instance is None else types.MethodType(self.function, instance)

                def __call__(self, *args):
                    return self.function(*args)
            """,
        )
        self.write("hr_binding_bus.py", "handlers = []\n")
        source = """
            import functools
            import hr_binding_bus
            from hr_binding_command import command

            class Player:
                @command
                def jump(self):
                    return {result}

            @command
            def spawn():
                return {result}

            def impl(kind):
                return (kind, {result})

            on_click = functools.partial(impl, "click")
            hr_binding_bus.handlers.append(on_click)
        """
        path = self.write("hr_binding_user.py", source.format(result=1))
        self.load("hr_binding_command")
        bus = self.load("hr_binding_bus")
        module = self.load("hr_binding_user")
        spawn, on_click, descriptor = module.spawn, module.on_click, module.Player.__dict__["jump"]
        callback = module.Player().jump

        for result in (2, 3):
            self.write("hr_binding_user.py", source.format(result=result))
            report = self.reload_files(path)

            self.assertEqual(report.reloaded, ["hr_binding_user"])
            self.assertIs(module.spawn, spawn)
            self.assertIs(module.Player.__dict__["jump"], descriptor)
            self.assertEqual((spawn(), callback(), module.Player().jump()), (result,) * 3)
            self.assertEqual(bus.handlers, [on_click])
            self.assertEqual(on_click(), ("click", result))

    def test_decorator_module_and_its_user_reloading_together_keep_the_wrapper(self) -> None:
        decorator_source = "def logged(function):\n    def wrapper(*args):\n        return {call}\n    return wrapper\n"
        user_source = "from hr_together_decorator import logged\n\n@logged\ndef work(x):\n    return x + {add}\n"
        decorator_path = self.write("hr_together_decorator.py", decorator_source.format(call="function(*args)"))
        user_path = self.write("hr_together_user.py", user_source.format(add=1))
        self.load("hr_together_decorator")
        module = self.load("hr_together_user")
        held = module.work

        self.write("hr_together_decorator.py", decorator_source.format(call="('v2', function(*args))"))
        self.write("hr_together_user.py", user_source.format(add=3))
        report = self.reload_files(decorator_path, user_path)

        self.assertEqual(sorted(report.reloaded), ["hr_together_decorator", "hr_together_user"])
        self.assertIs(module.work, held)
        self.assertEqual(held(1), ("v2", 4))

    def test_function_behind_a_decorator_object_of_the_same_module_runs_new_code(self) -> None:
        source = self.DECORATOR + "\n        @Command\n        def spawn():\n            return {result}\n"
        path = self.write("hr_command_local.py", source.format(result=1))
        module = self.load("hr_command_local")
        spawn = module.spawn

        self.write("hr_command_local.py", source.format(result=2))
        self.reload_files(path)

        self.assertIs(module.spawn, spawn)
        self.assertEqual(spawn(), 2)

    def test_incompatible_function_behind_a_decorator_object_does_not_reject_the_reload(self) -> None:
        self.write("hr_command.py", self.DECORATOR)
        source = """
            from hr_command import Command

            def make(offset, scale):
                @Command
                def spawn():
                    return {body}
                return spawn

            spawn = make(1, 10)
        """
        path = self.write("hr_command_closure.py", source.format(body="offset"))
        self.load("hr_command")
        module = self.load("hr_command_closure")

        self.write("hr_command_closure.py", source.format(body="offset * scale"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_command_closure"])
        self.assertEqual(module.make(2, 10)(), 20)

    def test_wrapper_made_by_another_modules_decorator_keeps_identity(self) -> None:
        self.write(
            "hr_plain_decorator.py",
            """
            registry = {}

            def command(function):
                def wrapper(*args):
                    return function(*args)
                registry[function.__name__] = wrapper
                return wrapper
            """,
        )
        source = "import hr_plain_decorator\n\n@hr_plain_decorator.command\ndef spawn():\n    return {result}\n"
        path = self.write("hr_plain_decorated.py", source.format(result=1))
        decorator = self.load("hr_plain_decorator")
        module = self.load("hr_plain_decorated")
        held = module.spawn

        self.write("hr_plain_decorated.py", source.format(result=2))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_plain_decorated"])
        self.assertIs(module.spawn, held)
        self.assertIs(decorator.registry["spawn"], held)
        self.assertEqual(held(), 2)

    def test_singledispatch_keeps_the_registrations_of_other_modules(self) -> None:
        source = """
            import functools

            class Token:
                pass

            @functools.singledispatch
            def describe(value):
                return "object{suffix}"

            @describe.register
            def _(value: int):
                return "int{suffix}"

            @describe.register
            def _(value: Token):
                return "token{suffix}"
        """
        path = self.write("hr_dispatch.py", source.format(suffix=""))
        self.write("hr_dispatch_other.py", "import hr_dispatch\n\n@hr_dispatch.describe.register\ndef _(value: str):\n    return 'str'\n")
        module = self.load("hr_dispatch")
        self.load("hr_dispatch_other")
        describe, token = module.describe, module.Token()

        self.write("hr_dispatch.py", source.format(suffix="!"))
        report = self.reload_files(path)

        self.assertEqual(report.reloaded, ["hr_dispatch"])
        self.assertIs(module.describe, describe)
        self.assertEqual([describe(None), describe(1), describe(token), describe("x")], ["object!", "int!", "token!", "str"])


class RepeatedRegistrationTests(HotReloadTestCase):
    BUS = "handlers = []\n\ndef subscribe(function):\n    handlers.append(function)\n    return function\n"

    def test_registration_repeated_by_a_reload_is_not_duplicated(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        source = """
            import hr_repeat_bus

            @hr_repeat_bus.subscribe
            def on_event():
                return {result}

            hr_repeat_bus.handlers.append(("tick", on_event))
        """
        path = self.write("hr_repeat.py", source.format(result=1))
        bus = self.load("hr_repeat_bus")
        module = self.load("hr_repeat")

        for result in (2, 3):
            self.write("hr_repeat.py", source.format(result=result))
            self.reload_files(path)

            self.assertEqual(len(bus.handlers), 2)
            self.assertIs(bus.handlers[0], module.on_event)
            self.assertEqual(bus.handlers[1], ("tick", module.on_event))
            self.assertEqual(bus.handlers[0](), result)

    def test_registration_that_the_file_adds_is_added(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        source = "import hr_repeat_bus\n\ndef on_event():\n    return 1\n\n{registrations}"
        path = self.write("hr_repeat_more.py", source.format(registrations="hr_repeat_bus.subscribe(on_event)\n"))
        bus = self.load("hr_repeat_bus")
        module = self.load("hr_repeat_more")
        bus.handlers.insert(0, "other")

        self.write("hr_repeat_more.py", source.format(registrations="hr_repeat_bus.subscribe(on_event)\n" * 2))
        self.reload_files(path)

        self.assertEqual(bus.handlers, ["other", module.on_event, module.on_event])

    def test_singleton_that_registers_itself_is_not_duplicated(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS + "by_name = {}\n")
        source = """
            import hr_repeat_bus

            class Manager:
                def __init__(self):
                    self.ticks = 0
                    hr_repeat_bus.subscribe(self.on_tick)
                    hr_repeat_bus.by_name["manager"] = self

                def on_tick(self):
                    self.ticks += {step}

            manager = Manager()
        """
        path = self.write("hr_repeat_singleton.py", source.format(step=1))
        bus = self.load("hr_repeat_bus")
        module = self.load("hr_repeat_singleton")
        manager = module.manager

        self.write("hr_repeat_singleton.py", source.format(step=10))
        self.reload_files(path)

        self.assertIs(module.manager, manager)
        self.assertEqual(len(bus.handlers), 1)
        self.assertIs(bus.handlers[0].__self__, manager)
        self.assertIs(bus.by_name["manager"], manager)
        bus.handlers[0]()
        self.assertEqual(manager.ticks, 10)

    LIBRARY = """
        import hr_repeat_bus

        groups = []

        class Manager:
            def __init__(self):
                hr_repeat_bus.subscribe(self.on_tick)

            def on_tick(self):
                return "tick"
    """

    USER = """
        import hr_repeat_library

        manager = hr_repeat_library.Manager()
        commands = {{"go": {result}}}
        hr_repeat_library.groups.append(commands)

        def value():
            return {result}
        {tail}
    """

    def test_objects_of_other_modules_classes_and_containers_stand_for_the_kept_ones(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        self.write("hr_repeat_library.py", self.LIBRARY)
        path = self.write("hr_repeat_user.py", self.USER.format(result=1, tail=""))
        bus = self.load("hr_repeat_bus")
        library = self.load("hr_repeat_library")
        module = self.load("hr_repeat_user")
        manager, commands = module.manager, module.commands

        self.write("hr_repeat_user.py", self.USER.format(result=1, tail="").replace("return 1", "return 2"))
        report = self.reload_files(path)

        self.assertEqual((report.reloaded, module.value()), (["hr_repeat_user"], 2))
        self.assertIs(module.manager, manager)
        self.assertEqual([handler.__self__ for handler in bus.handlers], [manager])
        self.assertEqual(len(library.groups), 1)
        self.assertIs(library.groups[0], commands)

        self.write("hr_repeat_user.py", self.USER.format(result=3, tail=""))
        self.reload_files(path)

        self.assertEqual(library.groups, [{"go": 3}])
        self.assertIs(library.groups[0], module.commands)

    def test_failed_reload_removes_what_its_objects_of_other_modules_classes_registered(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        self.write("hr_repeat_library.py", self.LIBRARY)
        path = self.write("hr_repeat_user.py", self.USER.format(result=1, tail=""))
        bus = self.load("hr_repeat_bus")
        library = self.load("hr_repeat_library")
        module = self.load("hr_repeat_user")
        manager, commands = module.manager, module.commands

        self.write("hr_repeat_user.py", self.USER.format(result=2, tail="raise RuntimeError('boom')"))
        report = self.reload_files(path)

        self.assertIn("hr_repeat_user", report.failed)
        self.assertEqual([handler.__self__ for handler in bus.handlers], [manager])
        self.assertEqual(len(library.groups), 1)
        self.assertIs(library.groups[0], commands)
        self.assertEqual(commands, {"go": 1})

    def test_objects_that_replace_registered_objects_are_registered_once(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        source = """
            import hr_repeat_bus

            class Node:
                def __init__(self, name):
                    self.name = name
                    hr_repeat_bus.handlers.append(self)

            first = Node("{first}")
            second = Node("{second}")
        """
        path = self.write("hr_repeat_replaced.py", source.format(first="a", second="b"))
        bus = self.load("hr_repeat_bus")
        module = self.load("hr_repeat_replaced")

        self.write("hr_repeat_replaced.py", source.format(first="b", second="a"))
        self.reload_files(path)

        self.assertEqual((module.first.name, module.second.name), ("b", "a"))
        self.assertEqual(bus.handlers, [module.first, module.second])

    def test_registrations_in_a_deque_follow_the_kept_classes(self) -> None:
        self.write(
            "hr_repeat_queue.py",
            """
            import collections

            queue = collections.deque(maxlen=8)

            class View:
                def __init_subclass__(cls, **kwargs):
                    super().__init_subclass__(**kwargs)
                    queue.append(cls)
            """,
        )
        source = "from hr_repeat_queue import View\n\nclass Main(View):\n    version = {version}\n\nclass Other(View):\n    pass\n"
        path = self.write("hr_repeat_views.py", source.format(version=1))
        registry = self.load("hr_repeat_queue")
        module = self.load("hr_repeat_views")

        for version in (2, 3):
            self.write("hr_repeat_views.py", source.format(version=version))
            self.reload_files(path)

            self.assertEqual(list(registry.queue), [module.Main, module.Other])
            self.assertEqual(registry.queue.maxlen, 8)

    def test_failed_module_after_a_module_that_replaced_a_registered_object(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        source_a = """
            import hr_repeat_bus

            class Manager:
                def __init__(self, step):
                    self.step = step
                    hr_repeat_bus.handlers.append(self)

            manager = Manager({step})
        """
        source_b = """
            import hr_repeat_bus
            from hr_repeat_first import Manager

            def on_event():
                return {result}
            {tail}
        """
        path_a = self.write("hr_repeat_first.py", source_a.format(step=1))
        path_b = self.write("hr_repeat_second.py", source_b.format(result=1, tail=""))
        bus = self.load("hr_repeat_bus")
        module_a = self.load("hr_repeat_first")
        self.load("hr_repeat_second")

        self.write("hr_repeat_first.py", source_a.format(step=2))
        self.write("hr_repeat_second.py", source_b.format(result=2, tail="hr_repeat_bus.handlers.append(on_event)\nraise RuntimeError('boom')"))
        report = self.reload_files(path_a, path_b)

        self.assertEqual((report.reloaded, sorted(report.failed)), (["hr_repeat_first"], ["hr_repeat_second"]))
        self.assertEqual(self.warnings, [])
        self.assertEqual(bus.handlers, [module_a.manager])
        self.assertEqual(module_a.manager.step, 2)

    def test_failed_reload_keeps_one_registration(self) -> None:
        self.write("hr_repeat_bus.py", self.BUS)
        source = "import hr_repeat_bus\n\n@hr_repeat_bus.subscribe\ndef on_event():\n    return {result}\n{tail}"
        path = self.write("hr_repeat_failed.py", source.format(result=1, tail=""))
        bus = self.load("hr_repeat_bus")
        module = self.load("hr_repeat_failed")

        self.write("hr_repeat_failed.py", source.format(result=2, tail="raise RuntimeError('boom')\n"))
        self.reload_files(path)

        self.assertEqual(bus.handlers, [module.on_event])
        self.assertEqual(bus.handlers[0](), 1)


def tearDownModule() -> None:
    sys.path.remove(str(PLUGIN_PYTHON_DIR))
    sys.modules.pop("ue_hotreload", None)
    if _original_ue is None:
        sys.modules.pop("ue", None)
    else:
        sys.modules["ue"] = _original_ue


if __name__ == "__main__":
    unittest.main()
