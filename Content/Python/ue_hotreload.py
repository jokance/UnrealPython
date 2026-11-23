"""Hot reload for UnrealPython scripts.

In editor builds UnrealPython watches the project script directories and calls
:func:`reload_modified` with the ``.py`` files that changed. Scripts can also call
:func:`reload_files` / :func:`reload_modules` directly, ``ue.ReloadModule``
calls :func:`reload_module`, and the ``UnrealPython.Reload`` console command
reloads on demand.

A reload updates a module in place and never changes the identity of what it
defined before: the module body re-executes, then every definition that existed
before gets its previous object back, updated from the reloaded one:

* a previous function runs the reloaded code; its object stays the same, also
  when the code uses other closure variables: the function then passes its
  calls on to the reloaded function;
* a previous class stays the class: methods, properties, static and class methods
  are updated in place and new members are added, so instances, subclasses,
  ``isinstance`` checks, and enum members are unaffected;
* classes defined with ``ue.uclass``, ``ue.ustruct``, or ``ue.uenum`` keep their
  Unreal type and their Python type; their functions run the reloaded code;
* any other global is data: it takes the value from the file when the file
  changed the statement that assigns it, and keeps its value otherwise. What
  changed is found by comparing the file with the source that the loaded
  version was executed from (see :func:`track_sources`); without that source,
  data keeps its value. A name listed in ``__reload_use_new__`` always takes
  the value from the file. Class attributes follow the same rules, with a
  ``__reload_use_new__`` declared in the class body.

A change that cannot keep the identity of a previous definition rejects the
module's reload: a class whose bases, metaclass, ``__slots__``, enum members, or
named tuple fields changed, a function that became a class, an Unreal type whose
definition changed or that takes the name of an existing Unreal type, or classes
that cannot be matched one to one with their previous versions. Every definition
is checked before anything is updated, and if updating raises anyway, what was
updated is undone.

A module whose reload is rejected or fails keeps its previous version, and the
log asks for a restart when a change was rejected. What its re-executed code
changed in the containers that referred to the module is rolled back before the
next module of the batch re-executes, entries that it added are removed, and the
Unreal types it added are discarded. The modules of the batch that did reload
keep their results, and the modules that import them see the classes that the
reload kept when they re-execute.

Optional module-level declarations:

* ``__reload_use_new__``: names of globals holding data that take the reloaded
  values on every reload, also when the file did not change their statements.
  Functions and classes defined by the module always keep their identity.
* ``__before_reload__()``: called on the module before it re-executes. Its return
  value is passed to ``__after_reload__``. Raising skips the module's reload.
* ``__after_reload__(state)``: called after the whole reload batch finished. If the
  module was not reloaded after ``__before_reload__`` ran, it is called on the
  restored previous version so it can undo what ``__before_reload__`` tore down.
"""

from __future__ import annotations

import abc
import ast
import builtins
import collections
import enum
import functools
import gc
import importlib
import importlib.machinery
import inspect
import os
import sys
import tokenize
import traceback
import types
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator, Mapping

import ue


__all__ = ["ReloadError", "ReloadReport", "reload_files", "reload_modified", "reload_module", "reload_modules", "track_sources"]

_USE_NEW_NAME = "__reload_use_new__"
_BEFORE_RELOAD_NAME = "__before_reload__"
_AFTER_RELOAD_NAME = "__after_reload__"
# Set on every type deriving from an Unreal type that a reload creates with a class statement: the type it re-creates,
# or None for a type that the reload adds. UnrealPython keeps the previous type, or rejects the reload when it cannot;
# it also rejects a type that the reload adds with the name of an existing Unreal type. For a type created without a
# class statement, or by a module that is not reloading, UnrealPython calls _find_previous_type instead.
_PREVIOUS_TYPE_NAME = "__reload_previous__"
# Set by UnrealPython on such a re-created type when it kept the previous one: (previous, reloaded) pairs of
# the Python callables behind its UFunctions and _post_init, to update in place.
_RELOAD_FUNCTIONS_NAME = "__reload_functions__"
# Set by UnrealPython on such a re-created type when it kept the previous one: the kept Python type.
_KEPT_NAME = "__reload_kept__"
# Set by UnrealPython on such a re-created type when it cannot keep the previous one: the reason.
_REJECTED_NAME = "__reload_rejected__"
# Set on a type that a reload added once its module's reload ended: True when the reload did not apply, so that
# ue.FlushGeneratedTypeReinstancing discards the Unreal type generated for it, and False when it applied.
_DISCARD_NAME = "__reload_discard__"
_RELOAD_MARKER_NAMES = (_PREVIOUS_TYPE_NAME, _RELOAD_FUNCTIONS_NAME, _KEPT_NAME, _REJECTED_NAME)
_LOG_PREFIX = "[HotReload]"

# Class entries that describe the class itself; a class updated in place keeps its own.
_CLASS_OWN_KEYS = frozenset({
    "__dict__",
    "__weakref__",
    "__module__",
    "__qualname__",
    "__slots__",
    "__firstlineno__",
    "__static_attributes__",
    "__orig_bases__",
    "__parameters__",
    "__type_params__",
    "__abstractmethods__",
    "_abc_impl",
    "__annotations__",
    "__annotate__",
    "__annotate_func__",
    "__annotations_cache__",
    _DISCARD_NAME,
    *_RELOAD_MARKER_NAMES,
})

# Definitions that ue.uclass/ue.ustruct/ue.uenum turn into reflected members.
_UNREAL_DEFINITION_TYPES = (ue.ValueDef, ue.PropertyDef, ue.FunctionDef)

# Value types of constants whose edits are reported when the previous value is kept.
_CONSTANT_TYPES = (bool, int, float, complex, str, bytes)

# Objects that refer to other objects and are rebuilt when those were re-created; see _ReferenceUpdate.
_WRAPPER_TYPES = (tuple, types.MethodType, weakref.ReferenceType, weakref.KeyedRef)

# Py_TPFLAGS_HEAPTYPE: set for the classes defined in Python, and for some types defined in C.
_HEAP_TYPE_FLAG = 1 << 9

# What an object holds references in, as far as the walks over the garbage collector's objects are concerned; see _object_kind.
# The kinds before _KIND_DICT hold no references that a reload updates in place.
_KIND_OTHER, _KIND_TYPE, _KIND_WRAPPER, _KIND_DICT, _KIND_LIST, _KIND_SET, _KIND_SLOTS, _KIND_CELL, _KIND_FUNCTION, _KIND_PARTIAL, _KIND_DEQUE = range(11)
# The kinds of the objects that are copied before a module re-executes, to roll back what a module that does not reload changed
_CONTAINER_KINDS = frozenset((_KIND_DICT, _KIND_LIST, _KIND_SET, _KIND_SLOTS))
# Added to the kind of the objects that also keep attributes in an instance dictionary; see _instance_dict.
_KIND_ATTRIBUTES = 16

# Functions compute their annotations on demand since Python 3.14. Looked up in the type's own entries: an
# attribute lookup on the type finds the '__annotate__' that every class has for its own annotations.
_LAZY_ANNOTATIONS = "__annotate__" in types.FunctionType.__dict__

# A function whose closure variables changed cannot take the reloaded code, because a function's closure cannot
# change size. It gets forwarding code instead, which passes every call on to the reloaded function; see
# _ModuleUpdate._forward. The forwarding code finds that function in this keyword-only parameter.
_TARGET_NAME = "__reload_target__"
_FORWARDING_FILENAME = "<ue_hotreload forwarding>"
# Kind of the function that is called (see _function_kind) -> statement that passes a call on to it
_FORWARDING_STATEMENTS = {
    "function": f"return {_TARGET_NAME}(*args, **kwargs)",
    "generator": f"return (yield from {_TARGET_NAME}(*args, **kwargs))",
    "coroutine": f"return await {_TARGET_NAME}(*args, **kwargs)",
}
# (kind, number of closure variables) -> forwarding code
_forwarding_codes: dict[tuple[str, int], types.CodeType] = {}

# An attribute, slot, or cell that held nothing.
_MISSING: Any = object()
# A reference that is removed rather than replaced.
_REMOVE: Any = object()

_is_reloading = False
# The module update whose module body is running; UnrealPython asks it about types created without a class statement.
_active_update: _ModuleUpdate | None = None
# id -> weak reference to a class that an earlier reload re-created and replaced with its previous version, or discarded;
# such a class is never a previous version. Classes are tracked by identity: a metaclass may make them unhashable.
_retired_classes: dict[int, weakref.ReferenceType[type]] = {}


@dataclass
class _SourceRecord:
    """The source that the loaded version of a module was executed from; see track_sources."""

    path: str
    text: str
    code: types.CodeType | None = None
    """The code that the module body was executed from, when the import system or a reload told."""

    statements: _SourceStatements | None = None
    """How the source binds names; worked out when a reload first compares a file with it."""


@dataclass
class _ModuleSource:
    """The source of a module as a reload finds it on disk, and what the reload needs to know about it.

    The parsed source is not kept: the walks over the garbage collector's objects would visit every node of it.
    """

    path: str
    text: str
    imports: set[str]
    """The names that the source imports; see _imported_names."""

    edits: _Edits | None
    """What the file changed since the loaded version of the module; None when the source of that version is unknown."""

    constructions: _Constructions | None
    """Which names the file binds to objects that it creates; None when the file could not be analysed."""

    statements: _SourceStatements | None
    """How the file binds names, which the next reload compares with; None when the file could not be analysed."""


# Module name -> the source of its loaded version, for the modules under the tracked directories
_source_records: dict[str, _SourceRecord] = {}
# Normalized paths of the directories whose modules are tracked
_tracked_directories: set[str] = set()
_source_hook_installed = False
# Module name -> normalized path of its source file, for the modules whose last reload failed; see reload_modified
_stale_modules: dict[str, str] = {}


@dataclass
class ReloadReport:
    """Summary of one reload batch."""

    reloaded: list[str] = field(default_factory=list)
    """Names of the modules that re-executed successfully, in reload order."""

    failed: dict[str, str] = field(default_factory=dict)
    """Module name to formatted error for modules that raised and kept their previous version."""

    rejected: dict[str, str] = field(default_factory=dict)
    """Module name to the changes that cannot keep the identity of previous definitions; these
    modules kept their previous version, and applying the changes requires a restart."""

    functions: int = 0
    """Functions updated in place."""

    classes: int = 0
    """Classes updated in place."""

    kept: int = 0
    """Globals that kept their previous values."""

    instances: int = 0
    """Instances created while the modules re-executed that moved to the classes kept by the reload."""

    rebound: int = 0
    """Always 0: a reload no longer rebinds names to new definitions; it rejects such changes instead."""

    references: int = 0
    """References in dictionaries, lists, sets, slots, closures, default arguments, and class attributes that moved
    to the objects kept by the reload, or that were reverted because their module kept its previous version."""

    @property
    def succeeded(self) -> bool:
        return not self.failed and not self.rejected


class ReloadError(RuntimeError):
    """Raised by :func:`reload_module` when the module kept its previous version."""


def reload_files(paths: Iterable[str]) -> ReloadReport:
    """Reload the loaded modules whose source files are in ``paths``.

    Files that do not belong to a loaded module are ignored; they are picked up
    by the next regular import.
    """

    return _reload(_modules_of_files(paths))


def reload_modified(paths: Iterable[str] | None = None) -> ReloadReport:
    """Reload the loaded modules whose source file differs from the source that they were executed from.

    With ``paths``, only the modules of those files are looked at: UnrealPython passes the files that changed on
    disk. Without, every module whose source is tracked is (see :func:`track_sources`). A file that still holds
    the source its module was executed from is skipped, so saving a file without changing it does not execute it
    again. A module without tracked source is reloaded when its file is in ``paths``.

    A module whose last reload failed is tried again when a module that it imports reloads, because the failure
    may have been that module's.
    """

    if paths is None:
        candidates = [module for name in list(_source_records) for module in [sys.modules.get(name)] if isinstance(module, types.ModuleType)]
    else:
        candidates = _modules_of_files(paths)
    return _reload(_with_stale_importers([module for module in candidates if _is_modified(module)]))


def track_sources(directories: Iterable[str]) -> None:
    """Remember the source that the modules under ``directories`` are executed from, starting with the loaded ones.

    UnrealPython calls this for the script directories that it watches. A reload compares the source of a module
    with the source of its loaded version: data takes the values of the statements that the file changed and
    keeps its values elsewhere, and :func:`reload_modified` skips the files that did not change. Without the
    source of the loaded version, data keeps its previous values unless it is listed in ``__reload_use_new__``.
    """

    _tracked_directories.update(_normalize_path(str(directory)) for directory in directories)
    _install_source_hook()
    for name, module in list(sys.modules.items()):
        source_path = _module_source_path(name, module)
        if source_path is not None and name not in _source_records:
            _remember_source(name, source_path)


def reload_modules(modules: Iterable[str | types.ModuleType]) -> ReloadReport:
    """Reload loaded modules given as module objects or module names."""

    resolved: list[types.ModuleType] = []
    for module_or_name in modules:
        module = sys.modules.get(module_or_name) if isinstance(module_or_name, str) else module_or_name
        if not isinstance(module, types.ModuleType):
            ue.LogWarning(f"{_LOG_PREFIX} Skipping {module_or_name!r}; it is not a loaded module.")
            continue

        if module not in resolved:
            resolved.append(module)

    return _reload(resolved)


def reload_module(module: str | types.ModuleType) -> types.ModuleType:
    """Reload one loaded module, given as a module object or a module name, and return it.

    ``ue.ReloadModule`` calls this in the editor. Raises :class:`ReloadError` when the
    module kept its previous version because its reload was rejected or failed.
    """

    name = module if isinstance(module, str) else module.__name__
    report = reload_modules([module])
    if name in report.rejected:
        raise ReloadError(
            f"{name} was not reloaded because these changes cannot keep the identity of existing definitions: "
            f"{report.rejected[name]}. The previous version keeps running; restart to apply the changes."
        )

    if name in report.failed:
        raise ReloadError(f"Failed to reload {name}; the previous version stays active.\n{report.failed[name]}")

    if name not in report.reloaded:
        raise ReloadError(f"{name} was not reloaded; see the log for the reason.")

    return sys.modules[name]


def _find_previous_type(cls: type) -> Any:
    """Tell UnrealPython whether a reload creates a type that has no reload marker.

    Such a type was created without a class statement (``ue.uclass()(type(...))``), or by a module that is not
    reloading, such as a factory function of another module that the reloading module calls. Returns False when
    no module is re-executing. For a type of the re-executing module, returns the type that it re-creates, or
    None for a type that the reload adds, and raises when the change cannot keep the identity of the previous
    type. For a type of another module, returns Ellipsis: UnrealPython re-creates the generated type with its
    name, if there is one, because the reload cannot match it otherwise.
    """

    update = _active_update
    if update is None:
        return False

    if cls.__dict__.get("__module__") == update.name:
        return update.register_class(cls)

    update.foreign_types.append(cls)
    return ...


def _reload(modules: list[types.ModuleType]) -> ReloadReport:
    global _is_reloading

    report = ReloadReport()
    if _is_reloading:
        ue.LogWarning(f"{_LOG_PREFIX} Ignoring a nested reload request.")
        return report

    modules = [module for module in modules if _can_reload(module)]
    if not modules:
        return report

    _is_reloading = True
    try:
        _reload_batch(modules, report)
    finally:
        _is_reloading = False

    _log_report(report)
    return report


def _reload_batch(modules: list[types.ModuleType], report: ReloadReport) -> None:
    importlib.invalidate_caches()
    # A file that does not compile is reported right away: nothing is torn down or looked up for it.
    sources: dict[str, _ModuleSource] = {}
    modules = [module for module in modules if _read_module_source(module, sources, report)]
    if not modules:
        return

    modules, dependencies = _sort_by_dependencies(modules, sources)
    # Unreachable classes would make the classes of a module ambiguous; see _ModuleUpdate._previous_class.
    gc.collect()
    session = _ReloadSession(report)
    session.sources = sources
    after_reload_states: list[tuple[types.ModuleType, Any]] = []

    try:
        session.prepare(modules)
        for module in modules:
            # The module may read what the modules it imports registered while they re-executed.
            session.settle_pending(dependencies[module.__name__])
            attempt = _reload_module(module, session)
            if attempt.call_after_reload:
                after_reload_states.append((module, attempt.state))

        # Also discards the Unreal types added by the modules whose reload did not apply.
        ue.FlushGeneratedTypeReinstancing()
        session.update_references()
    except Exception:
        # A fault of the reloader itself; the report must still describe what took effect.
        error = traceback.format_exc()
        ue.LogError(f"{_LOG_PREFIX} The reload batch stopped because of an internal error.\n{error}")
        for module in modules:
            name = module.__name__
            if name not in report.reloaded and name not in report.failed and name not in report.rejected:
                report.failed[name] = f"The reload batch stopped before this module was reloaded.\n{error}"
    finally:
        try:
            session.finish()
        except Exception:
            ue.LogError(f"{_LOG_PREFIX} Cleaning up after the reload batch failed.\n{traceback.format_exc()}")

        # Modules that tore down state in __before_reload__ get to restore it, whatever happened afterwards.
        for module, state in after_reload_states:
            _call_after_reload(module, state)


def _can_reload(module: types.ModuleType) -> bool:
    name = module.__name__
    if module is sys.modules.get(__name__):
        ue.LogWarning(f"{_LOG_PREFIX} {name} cannot reload itself.")
        return False

    if sys.modules.get(name) is not module:
        ue.LogWarning(f"{_LOG_PREFIX} Skipping {name}; it is not registered in sys.modules under its own name.")
        return False

    return True


@dataclass
class _ReloadAttempt:
    state: Any = None
    call_after_reload: bool = False


class _RestartRequired(Exception):
    """Raised while a module re-executes when a change cannot keep the identity of a previous definition."""


def _reload_module(module: types.ModuleType, session: _ReloadSession) -> _ReloadAttempt:
    """Re-execute one module, then update its previous definitions in place or keep its previous version.

    The references to what this module created are settled before the modules that import it re-execute, so that
    they see the classes that the reload kept; when the module does not reload, they are settled right away, so
    that every later module sees the state before this module.
    """

    name = module.__name__
    attempt = _ReloadAttempt()

    before_reload = module.__dict__.get(_BEFORE_RELOAD_NAME)
    if callable(before_reload):
        try:
            attempt.state = before_reload()
        except BaseException:
            # SystemExit included: a script must not stop the batch halfway.
            session.report.failed[name] = traceback.format_exc()
            return attempt

    # Snapshot after __before_reload__ so a restore keeps the state it left behind.
    update = _ModuleUpdate(session, module, dict(module.__dict__))
    update.baseline = session.baseline(name)
    source = session.sources.get(name)
    if source is not None:
        update.edits, update.constructions = source.edits, source.constructions
    update.record = _source_record(module)
    _remove_cached_bytecode(module)

    # The batch started with a full collection, so every object that existed then is in the oldest generation.
    # With the collector held off until the update is decided, the young generations hold what the batch created;
    # see _ModuleUpdate._created_ids.
    collecting = gc.isenabled()
    gc.disable()
    try:
        outcome = update.run()
        reloaded = outcome.error is None and not outcome.reasons
        problems = [] if reloaded else update.restore()
    finally:
        # From here on the collector moves objects out of the young generations.
        update.created_ids = frozenset()
        if collecting:
            gc.enable()

    _stale_modules.pop(name, None)
    if reloaded:
        session.report.reloaded.append(name)
        attempt.call_after_reload = True
        session.pending.append(update)
        if source is not None:
            _source_records[name] = _SourceRecord(source.path, source.text, update.module_code, source.statements)
        else:
            _source_records.pop(name, None)
        return attempt

    reasons = outcome.reasons
    session.settle([update], failed=True)
    if outcome.error is not None and outcome.raised_by_module and problems:
        # The module raised as a consequence of a change that cannot keep its identity, such as a removed decorator.
        reasons = [*problems, f"re-executing the module then raised {_last_line(outcome.error)}"]

    if reasons:
        session.report.rejected[name] = "; ".join(_unique(reasons))
    else:
        session.report.failed[name] = outcome.error or "The reload stopped without an error."
        if source is not None:
            _stale_modules[name] = source.path

    # Let the previous version undo what its __before_reload__ tore down.
    attempt.call_after_reload = callable(before_reload)
    return attempt


def _call_after_reload(module: types.ModuleType, state: Any) -> None:
    after_reload = module.__dict__.get(_AFTER_RELOAD_NAME)
    if not callable(after_reload):
        return

    try:
        after_reload(state)
    except BaseException:
        ue.LogError(f"{_LOG_PREFIX} {module.__name__}.{_AFTER_RELOAD_NAME} failed.\n{traceback.format_exc()}")


class _ModuleRecord:
    """What a module of the batch defined before the batch started, and the containers that referred to it."""

    def __init__(self, module: types.ModuleType) -> None:
        self.name = module.__name__
        # id -> function or class that the module defines (with the functions of its classes), or closure that its globals
        # hold, such as a callback that a factory of another module made for it
        self.definitions: dict[int, Any] = {}
        # id -> class defined by the module; instances of these classes belong to the module too
        self.classes: dict[int, type] = {}
        self.classes_by_qualname: dict[str, list[type]] = {}
        # ids of the classes that the module's globals hold, directly or nested
        self.held_class_ids: frozenset[int] = frozenset()
        # id -> tuple, bound method, or weak reference that refers to the module's definitions
        self.wrappers: dict[int, Any] = {}
        # id -> bound method or weak reference that refers to an instance of the module's classes
        self.instance_wrappers: dict[int, Any] = {}
        # Dictionaries (class dictionaries included), lists, sets, and objects with __slots__ that refer to the module
        self.containers: dict[int, Any] = {}
        for value in module.__dict__.values():
            # The module's functions, and closures that factories of other modules made for it (callbacks, say)
            if type(value) is types.FunctionType and (value.__module__ == self.name or value.__closure__ is not None):
                self.definitions[id(value)] = value
        held_classes = _module_classes(module.__dict__, self.name)
        self.held_class_ids = frozenset(map(id, held_classes))
        for cls in held_classes:
            self.add_class(cls)

    def add_class(self, cls: type) -> list[int]:
        """Record a class of the module; returns the ids of the definitions that this added."""

        if id(cls) in self.classes:
            return []

        self.classes[id(cls)] = cls
        added = [id(cls)]
        self.definitions[id(cls)] = cls
        self.classes_by_qualname.setdefault(_class_attribute(cls, "__qualname__"), []).append(cls)
        for member in list(_class_attribute(cls, "__dict__").values()):
            for function in _member_functions(member):
                if id(function) not in self.definitions:
                    self.definitions[id(function)] = function
                    added.append(id(function))
        return added

    def add_container(self, container: Any) -> None:
        self.containers[id(container)] = container

    def refers_to(self, value: Any) -> bool:
        if id(value) in self.definitions or id(value) in self.wrappers or id(value) in self.instance_wrappers or id(type(value)) in self.classes:
            return True

        # A wrapper created after the batch started, such as a tuple that a registration built
        if type(value) in _WRAPPER_TYPES:
            return any(id(part) in self.definitions or id(type(part)) in self.classes for part in _wrapper_parts(value))

        return False


class _ReloadSession:
    """State shared by the modules of one reload batch."""

    def __init__(self, report: ReloadReport) -> None:
        self.report = report
        # id(re-created object) -> (re-created object, previous object it corresponds to). Re-executing a module
        # creates new classes and functions; whatever the module stored them in is moved to the previous objects.
        self.redirects: dict[int, tuple[Any, Any]] = {}
        # id(object) -> (object, module name) for the classes and functions that re-executing a module whose reload
        # did not apply created, and the members of its enums
        self.discarded: dict[int, tuple[Any, str]] = {}
        # id(code) -> (code, module name) for the code compiled for a module whose reload did not apply; the functions
        # running it were created by that module's re-execution
        self.discarded_code: dict[int, tuple[types.CodeType, str]] = {}
        # id(code) -> (code of a nested function before the batch, its reloaded code); functions that were created
        # before the reload and still run the previous code, such as callbacks, take the reloaded code
        self.code_updates: dict[int, tuple[types.CodeType, types.CodeType]] = {}
        # Module name -> what the module defined before the batch
        self.records: dict[str, _ModuleRecord] = {}
        # id -> class, for every class that existed before the batch: those were not created by it
        self.preexisting_classes: dict[int, type] = {}
        # Module name -> its baseline, for the modules whose reload did not apply; see baseline()
        self.baselines: dict[str, dict[int, tuple[Any, Any]]] = {}
        # Types flagged with _DISCARD_NAME, to clean up once UnrealPython handled them
        self.flagged_types: list[type] = []
        # Updates of modules that reloaded and whose references are not settled yet; see settle_pending
        self.pending: list[_ModuleUpdate] = []
        # id -> container that settling changed; it refers to the batch's modules now, so every later baseline copies it
        self.touched: dict[int, Any] = {}
        # Classes that the batch created; their dictionaries are class dictionaries too
        self.created_classes: list[type] = []
        self.slot_descriptors: dict[int, tuple[Any, ...]] = {}
        # id(type) -> kind of its objects; see _object_kind
        self.object_kinds: dict[int, int] = {}
        # id(dictionary of a class) -> class, for the classes that existed before the batch or that it created; filled on
        # first use. It exists from the start so that the reference updates always recognize it as the reloader's own.
        self.class_dicts: dict[int, type] = {}
        self.class_dicts_filled = False
        # ids of the objects that existed before the batch and that an object of the batch replaces, because the
        # name that held them takes the reloaded value; see _ModuleUpdate.commit
        self.superseded: set[int] = set()
        # Module name -> the source of the module as the batch found it
        self.sources: dict[str, _ModuleSource] = {}
        # Module name -> names that its source imports; see imported_names
        self.import_names: dict[str, set[str]] = {}

    def previous_of(self, value: Any) -> Any:
        redirect = self.redirects.get(id(value))
        return redirect[1] if redirect is not None and redirect[0] is value else value

    def imported_names(self, name: str, module: types.ModuleType) -> set[str]:
        names = self.import_names.get(name)
        if names is None:
            source = self.sources.get(name)
            names = source.imports if source is not None else _imported_names(module)
            self.import_names[name] = names
        return names

    def prepare(self, modules: list[types.ModuleType]) -> None:
        """Record what the modules about to reload define, and find the containers that refer to their definitions or instances.

        Two passes over the garbage collector's objects: the first indexes every class (a factory may have registered
        classes of the modules that no global holds) and the tuples, bound methods, and weak references that refer to
        the modules' definitions; the second finds the dictionaries, lists, sets, and objects with __slots__ that refer
        to them, directly or through such a wrapper. Only the built-in storage of containers is read: user-defined
        iteration and attribute access never run.
        """

        self.records = {module.__name__: _ModuleRecord(module) for module in modules}
        definition_owners: dict[int, list[_ModuleRecord]] = {}
        class_owners: dict[int, _ModuleRecord] = {}
        for record in self.records.values():
            for key in record.definitions:
                definition_owners.setdefault(key, []).append(record)
            for key in record.classes:
                class_owners[key] = record

        kinds = self.object_kinds
        slot_cache = self.slot_descriptors
        objects = gc.get_objects()
        for obj in objects:
            obj_type = type(obj)
            kind = kinds.get(id(obj_type))
            if kind is None:
                kind = _object_kind(obj_type, kinds, slot_cache)
            if kind != _KIND_TYPE and kind != _KIND_WRAPPER:
                continue

            try:
                if kind == _KIND_TYPE:
                    self.preexisting_classes[id(obj)] = obj
                    module_name = _class_attribute(obj, "__dict__").get("__module__")
                    record = self.records.get(module_name) if type(module_name) is str else None
                    if record is not None and not _is_retired(obj):
                        for key in record.add_class(obj):
                            definition_owners.setdefault(key, []).append(record)
                        class_owners[id(obj)] = record
                else:
                    for part in _wrapper_parts(obj):
                        for record in definition_owners.get(id(part), ()):
                            record.wrappers[id(obj)] = obj
                        # A callback bound to an instance; tuples of instances are too common to follow.
                        owner = class_owners.get(id(type(part))) if obj_type is not tuple else None
                        if owner is not None:
                            owner.instance_wrappers[id(obj)] = obj
            except Exception:
                continue

        reference_owners: dict[int, list[_ModuleRecord]] = {key: list(records) for key, records in definition_owners.items()}
        for record in self.records.values():
            for key in record.wrappers:
                reference_owners.setdefault(key, []).append(record)
        definition_reference_ids = frozenset(reference_owners)
        for record in self.records.values():
            for key in record.instance_wrappers:
                reference_owners.setdefault(key, []).append(record)
        reference_ids = frozenset(reference_owners)
        class_ids = frozenset(class_owners)
        no_ids: frozenset[int] = frozenset()
        # Instances of the modules' classes count only in registries: objects that some module's globals or classes hold.
        # Elsewhere, such as in the attributes of every object of an object graph, they are no registration.
        registry_ids = _registry_ids()

        get_referents = gc.get_referents
        for obj in objects:
            obj_type = type(obj)
            kind = kinds.get(id(obj_type))
            if kind is None:
                kind = _object_kind(obj_type, kinds, slot_cache)
            if kind < _KIND_DICT:
                continue

            try:
                if id(obj) in registry_ids:
                    ids, instance_class_ids = reference_ids, class_ids
                elif kind == _KIND_ATTRIBUTES:
                    # Most objects: their attributes do not refer to the modules. An instance of a class of the
                    # modules refers to that class, as its type, which is not an attribute.
                    referents = get_referents(obj)
                    if definition_reference_ids.isdisjoint(map(id, referents)):
                        continue
                    if id(obj_type) in definition_reference_ids and definition_reference_ids.isdisjoint(id(referent) for referent in referents if referent is not obj_type):
                        continue
                    ids, instance_class_ids = definition_reference_ids, no_ids
                else:
                    ids, instance_class_ids = definition_reference_ids, no_ids

                if kind & _KIND_ATTRIBUTES:
                    containers = _containers_of(obj, obj_type, kind, ids, instance_class_ids)
                elif kind in _CONTAINER_KINDS:
                    containers = (obj,)
                else:
                    continue

                for container in containers:
                    container_kind = kind & ~_KIND_ATTRIBUTES if container is obj else _KIND_DICT
                    references = _container_references(container, container_kind, ids, instance_class_ids, slot_cache)
                    if references is None:
                        continue

                    related: dict[str, _ModuleRecord] = {}
                    for value in references:
                        for record in reference_owners.get(id(value), ()):
                            related[record.name] = record
                        owner = class_owners.get(id(type(value)))
                        if owner is not None:
                            related[owner.name] = owner
                    for record in related.values():
                        record.add_container(container)
            except Exception:
                continue

    def baseline(self, name: str) -> dict[int, tuple[Any, Any]]:
        """Copy the containers that refer to a module, right before it re-executes.

        When the module's reload does not apply, what its code changed in them is rolled back to these copies, which
        include what the modules reloaded before it in the batch changed.
        """

        record = self.records[name]
        baseline: dict[int, tuple[Any, Any]] = {}
        for key, container in [*record.containers.items(), *self.touched.items()]:
            try:
                baseline[key] = (container, _container_state(container, self.slot_descriptors))
            except Exception:
                continue
        return baseline

    def redirect(self, pairs: Iterable[tuple[Any, Any]]) -> None:
        for reloaded, previous in pairs:
            if reloaded is not previous:
                self.redirects[id(reloaded)] = (reloaded, previous)

    def discard(self, update: _ModuleUpdate) -> None:
        """Record what re-executing a module whose reload does not apply created, to revert the references to it."""

        self.redirect(update.counterparts.values())
        self.redirect(update.pairs.values())
        for obj in update.created_objects():
            self.discarded[id(obj)] = (obj, update.name)
        for code in update.code_objects:
            self.discarded_code[id(code)] = (code, update.name)
        self.baselines[update.name] = update.baseline

    def settle_pending(self, imports: Iterable[str]) -> None:
        """Settle the modules that reloaded and that a module about to re-execute imports, with the others still pending."""

        pending_names = {update.name for update in self.pending}
        if pending_names.isdisjoint(imports):
            return

        updates, self.pending = self.pending, []
        self.settle(updates, failed=False)

    def settle(self, updates: list[_ModuleUpdate], failed: bool) -> None:
        """Settle what modules' re-execution changed elsewhere, before the next module of the batch re-executes.

        When the modules reloaded, the registries that hold the classes they re-created get the classes they kept. When
        a module did not, what it changed in the containers that referred to it is rolled back, and the references to
        what it created are reverted. The containers this touches refer to the batch's modules now, so the modules that
        follow copy them into their baselines.
        """

        names = ", ".join(update.name for update in updates)
        settlement = _ReferenceUpdate(self, updates)
        try:
            settlement.settle(failed)
        except Exception:
            settlement.errors += 1
            ue.LogError(f"{_LOG_PREFIX} Settling the references to {names} failed.\n{traceback.format_exc()}")

        self.report.instances += settlement.instances
        self.report.references += settlement.references
        for container in settlement.touched:
            self.touched[id(container)] = container
        if settlement.errors:
            ue.LogWarning(f"{_LOG_PREFIX} {settlement.errors} objects raised while the references to {names} were settled.")

    def update_references(self) -> None:
        """Move references to re-created objects to the previous objects that stay in use.

        Code run while a module re-executes (``__init_subclass__``, decorators, registration calls,
        default arguments) may store the re-created classes and functions anywhere. When the module
        reloaded, the previous objects are the ones in use, so the references and the instances of the
        re-created classes move to them. When the module kept its previous version, what its code stored
        is reverted instead.
        """

        if not self.redirects and not self.discarded and not self.discarded_code and not self.code_updates:
            return

        update = _ReferenceUpdate(self)
        update.run()
        self.report.instances += update.instances
        self.report.references += update.references
        self.report.functions += update.functions
        if update.errors:
            ue.LogWarning(f"{_LOG_PREFIX} {update.errors} objects raised while their references to reloaded definitions were updated.")

    def class_of_dict(self, container: dict[Any, Any]) -> type | None:
        """The class whose own dictionary this is, among the classes that existed before the batch or that it created."""

        if not self.class_dicts_filled:
            self.class_dicts_filled = True
            for cls in self.preexisting_classes.values():
                self._add_class_dict(cls)
        for cls in self.created_classes:
            self._add_class_dict(cls)
        self.created_classes.clear()

        owner = self.class_dicts.get(id(container))
        if owner is not None or not (dict.__contains__(container, "__module__") and dict.__contains__(container, "__doc__")):
            return owner

        # Possibly the dictionary of a class that a module imported during the batch defined
        for referrer in gc.get_referrers(container):
            if issubclass(type(referrer), type) and _class_dict_of(referrer) is container:
                self.class_dicts[id(container)] = referrer
                return referrer
        return None

    def _add_class_dict(self, cls: type) -> None:
        class_dict = _class_dict_of(cls)
        if class_dict is not None:
            self.class_dicts[id(class_dict)] = cls

    def finish(self) -> None:
        """Clean up after the batch: flags that UnrealPython did not consume, and classes that are no longer in use."""

        for cls in self.flagged_types:
            if _DISCARD_NAME in cls.__dict__:
                type.__delattr__(cls, _DISCARD_NAME)

        for reloaded, _ in self.redirects.values():
            if issubclass(type(reloaded), type):
                _retire(reloaded)
        for obj, _ in self.discarded.values():
            if issubclass(type(obj), type):
                _retire(obj)


@dataclass
class _Outcome:
    error: str | None = None
    """Formatted error that stopped the reload."""

    reasons: list[str] = field(default_factory=list)
    """Changes that cannot keep the identity of a previous definition."""

    raised_by_module: bool = False
    """Whether the module body raised, as opposed to checking or updating its definitions."""


class _ModuleUpdate:
    """Re-executes one module and updates the previous versions of its definitions from the re-created ones.

    The same traversal runs twice: :meth:`check` only collects the changes that cannot keep the identity
    of a previous definition, and :meth:`apply` updates the previous definitions once none was found.
    :meth:`apply` records how to undo each update, so that a failure halfway leaves nothing updated.
    """

    def __init__(self, session: _ReloadSession, module: types.ModuleType, old_namespace: dict[str, Any]) -> None:
        self.session = session
        self.module = module
        self.name = module.__name__
        self.old_namespace = old_namespace
        self.old_classes = _module_classes(old_namespace, self.name)
        # Qualified name -> previous class that the globals hold; None when several have that name
        self.previous_classes = _index_by_qualname(self.old_classes)
        self.new_namespace: dict[str, Any] = {}
        # Every class that re-executing the module created, in order, including the classes whose class statement raised
        self.built: list[type] = []
        self.built_ids: set[int] = set()
        # Qualified name -> number of classes that re-executing the module created with it
        self.created_counts: dict[str, int] = {}
        # Qualified name -> class last created by a class statement
        self.built_classes: dict[str, type] = {}
        # Classes that the re-executed module's globals hold and that the reload created, also without a class statement
        self.final_classes: list[type] = []
        # Types deriving from Unreal types that other modules (factories) created while this module re-executed
        self.foreign_types: list[type] = []
        # The code objects compiled for the module, which tell the functions it creates from earlier ones
        self.code_objects: list[types.CodeType] = []
        self.code_ids: frozenset[int] = frozenset()
        # id(kept Unreal type) -> (type, its entries before the module re-executed); code run later in the module,
        # such as an outer class decorator, changes the kept type itself
        self.unreal_type_states: dict[int, tuple[type, dict[str, Any]]] = {}
        # ids of the foreign types whose previous version UnrealPython kept
        self.kept_foreign_ids: set[int] = set()
        # Copies of the containers that refer to the module; see _ReloadSession.baseline
        self.baseline: dict[int, tuple[Any, Any]] = {}
        # id(re-created class or enum member) -> (re-created object, previous object), paired by qualified name
        self.counterparts: dict[int, tuple[Any, Any]] = {}
        # id(re-created definition) -> (re-created definition, previous definition), as the traversal pairs them
        self.pairs: dict[int, tuple[Any, Any]] = {}
        self.early_reasons: list[str] = []
        self.problems: list[str] = []
        # What the file changed since the loaded version of the module, or None when that version's source is unknown
        self.edits: _Edits | None = None
        # (label, previous value, reloaded value) for the data that takes the reloaded value; module globals have no dot in their label
        self.taken: list[tuple[str, Any, Any]] = []
        # Labels of the data that takes the reloaded value because the file changed its statement
        self.applied_edits: list[str] = []
        # The namespaces of the loaded modules, listed on first use; see _is_instance_pair
        self.module_namespaces: list[dict[str, Any]] | None = None
        # ids of the objects that the garbage collector lists as created since the batch started, listed on first
        # use; see _created_ids
        self.created_ids: frozenset[int] | None = None
        # Which names the file binds to objects that it creates; None when unknown. See _ModuleSource.
        self.constructions: _Constructions | None = None
        # The source that the loaded version of the module was executed from, if it is tracked
        self.record: _SourceRecord | None = None
        # The code that the loader compiled for the module body, once the module re-executed
        self.module_code: types.CodeType | None = None
        # Code of the loaded version -> the reloaded code of the same function, worked out on first use; see
        # _loaded_code_lineage
        self.lineage: dict[types.CodeType, types.CodeType] | None = None
        self.lineage_known = False
        # (previous object, object that takes its place) for the callables that a name no longer holds because the
        # definition changed its kind, such as a function that lost its functools.lru_cache
        self.replaced: list[tuple[Any, Any]] = []
        # (kept container, re-created container) for the dictionaries, lists, and sets that keep their values
        self.kept_containers: list[tuple[Any, Any]] = []
        self.applying = False
        self.merged_classes: list[type] = []
        self.edited_constants: list[str] = []
        self.ignored_use_new: list[str] = []
        self.functions = 0
        self.classes = 0
        self.kept = 0
        # id(code) -> (code of a nested function, its reloaded code); see _ReloadSession.code_updates
        self.code_updates: dict[int, tuple[types.CodeType, types.CodeType]] = {}
        # (undo function, arguments) for each update made by apply, in order
        self.journal: list[tuple[Callable[..., None], tuple[Any, ...]]] = []

    def run(self) -> _Outcome:
        """Re-execute the module, check its definitions, and update the previous ones when nothing prevents it."""

        try:
            self.execute()
        except _RestartRequired:
            return _Outcome(reasons=self.rejections(), raised_by_module=True)
        except BaseException:
            # A change UnrealPython rejected surfaces as the error of the class statement that made it. SystemExit
            # and KeyboardInterrupt are caught too: the module must get its previous version back.
            reasons = self.rejections()
            return _Outcome(error=None if reasons else traceback.format_exc(), reasons=reasons, raised_by_module=True)

        try:
            reasons = self.check()
        except Exception:
            return _Outcome(error=traceback.format_exc())

        if reasons:
            return _Outcome(reasons=reasons)

        try:
            self.apply()
        except Exception:
            error = traceback.format_exc()
            self.undo()
            return _Outcome(error=error)

        self.commit()
        return _Outcome()

    def execute(self) -> None:
        """Re-execute the module body, recording the classes and the code it creates."""

        global _active_update

        build_class = builtins.__build_class__

        def record_build_class(func: Any, name: str, *bases: Any, **kwargs: Any) -> Any:
            try:
                cls = build_class(func, name, *bases, **kwargs)
            except BaseException:
                # The class statement may have raised after creating its class (in __init_subclass__ or a metaclass),
                # and code may have registered that class already; it is a subclass of the first base.
                base = next((base for base in bases if issubclass(type(base), type)), object)
                self._record_failed_class(base, func.__qualname__)
                raise

            self._on_class_built(cls)
            return cls

        builtins.__build_class__ = record_build_class
        unwrap_loader = self._record_compiled_code()
        _active_update = self
        try:
            importlib.reload(self.module)
        finally:
            _active_update = None
            unwrap_loader()
            builtins.__build_class__ = build_class
            self.new_namespace = dict(self.module.__dict__)
            # Globals that the module did not re-execute still hold previous classes.
            preexisting = self.session.preexisting_classes
            self.final_classes = [cls for cls in _module_classes(self.new_namespace, self.name) if id(cls) not in preexisting]
            self.session.created_classes.extend(self.built)
            self.session.created_classes.extend(self.final_classes)

    def rejections(self) -> list[str]:
        """Changes found while the module re-executed that cannot keep the identity of a previous definition."""

        rejected_by_unreal = [
            str(cls.__dict__[_REJECTED_NAME]) for cls in [*self.built, *self.foreign_types] if _REJECTED_NAME in cls.__dict__
        ]
        return _unique([*self.early_reasons, *rejected_by_unreal])

    def check(self) -> list[str]:
        """Return every change that cannot keep the identity of a previous definition, without updating anything."""

        self.applying = False
        self._update_definitions()
        return _unique([*self.rejections(), *self.problems])

    def apply(self) -> None:
        """Update the previous definitions from the re-created ones; :meth:`check` found nothing to reject."""

        self.applying = True
        self._update_definitions()
        if self.problems:
            ue.LogError(f"{_LOG_PREFIX} {self.name} changed while it was being reloaded: {'; '.join(self.problems)}")

        self._rebind_importers()
        self._rebase_added_classes()
        self._update_abstract_methods()
        self._remove_reload_markers()

    def undo(self) -> None:
        """Undo what :meth:`apply` updated before it raised."""

        while self.journal:
            undo, arguments = self.journal.pop()
            try:
                undo(*arguments)
            except Exception:
                ue.LogError(f"{_LOG_PREFIX} Could not undo an update made while reloading {self.name}.\n{traceback.format_exc()}")

    def commit(self) -> None:
        """Record what :meth:`apply` updated."""

        self.journal.clear()
        report = self.session.report
        report.functions += self.functions
        report.classes += self.classes
        report.kept += self.kept
        self.session.code_updates.update(self.code_updates)
        self.session.redirect(self.counterparts.values())
        self.session.redirect(self.pairs.values())
        # An object that a name no longer holds is replaced wherever it is referred to, when the file created the
        # object that takes its place.
        replaced = [(old, new) for label, old, new in self.taken if self._is_instance_pair(label, old, new)]
        for old, new in (*replaced, *self.replaced):
            self.session.redirects[id(old)] = (old, new)
            self.session.superseded.add(id(old))
        self._settle_added_unreal_types(discard=False)

        if self.applied_edits:
            ue.Log(f"{_LOG_PREFIX} {self.name} took the reloaded values of {', '.join(self.applied_edits)}, which the file changed.")

        if self.edited_constants:
            ue.LogWarning(
                f"{_LOG_PREFIX} {self.name} kept the previous values of {', '.join(self.edited_constants)}, "
                f"which the file changed; list them in {_USE_NEW_NAME} to apply the new values."
            )

        if self.ignored_use_new:
            ue.LogWarning(
                f"{_LOG_PREFIX} {self.name} lists {', '.join(_unique(self.ignored_use_new))} in {_USE_NEW_NAME}, but they "
                "hold functions or classes defined by the module, which keep their identity and are updated in place."
            )

    def restore(self) -> list[str]:
        """Keep the previous version of the module, and revert what the re-executed code changed.

        Returns the changes that cannot keep the identity of a previous definition among the definitions the
        module re-created, also when it stopped early.
        """

        namespace = self.module.__dict__
        namespace.clear()
        namespace.update(self.old_namespace)
        sys.modules[self.name] = self.module

        # Pair the re-created definitions with the previous ones, without updating anything.
        self.applying = False
        try:
            self._update_definitions(check_unmatched=False)
        except Exception:
            # Checking raised; that error is reported. The definitions it did not pair are reverted without a previous version.
            pass

        # The objects that would have replaced previous ones are reverted like everything else that the module created.
        for label, old, new in self.taken:
            if id(new) not in self.pairs and self._is_instance_pair(label, old, new):
                self.pairs[id(new)] = (new, old)

        self._remove_reload_markers()
        for previous, state in self.unreal_type_states.values():
            _restore_class_namespace(previous, state)
        self._settle_added_unreal_types(discard=True)
        self.session.discard(self)
        return list(self.problems)

    def created_objects(self) -> list[Any]:
        """The classes and functions that re-executing the module created, and the members of its enums.

        Only objects that did not exist before qualify: classes that did not exist before the batch, and functions
        that run code compiled for this re-execution. Functions that a new class or global merely refers to, such as
        functions of other modules or the functions that every enum class shares, are left alone.
        """

        created: dict[int, Any] = {}
        preexisting = self.session.preexisting_classes
        for cls in self._reloaded_classes():
            if id(cls) in preexisting:
                continue

            created[id(cls)] = cls
            if issubclass(cls, enum.Enum):
                for member in cls.__members__.values():
                    created[id(member)] = member
            for member in list(cls.__dict__.values()):
                for function in _member_functions(member):
                    if id(function.__code__) in self.code_ids:
                        created[id(function)] = function

        for value in self.new_namespace.values():
            if type(value) is types.FunctionType and id(value.__code__) in self.code_ids:
                created[id(value)] = value

        return list(created.values())

    def register_class(self, cls: type) -> type | None:
        """Record a class that re-executing the module created, and return its previous version.

        Raises :class:`_RestartRequired` when the change cannot keep the identity of an Unreal type.
        """

        if id(cls) not in self.built_ids:
            self._add_built(cls)
            qualname = cls.__qualname__
            self.created_counts[qualname] = self.created_counts.get(qualname, 0) + 1
        self.built_classes[cls.__qualname__] = cls
        previous = self._previous_class(cls)
        unreal = _is_unreal_type(cls)
        if previous is not None and unreal != _is_unreal_type(previous):
            self._reject_early(f"{cls.__qualname__} changed between a Python class and an Unreal type")

        if unreal and previous is not None:
            # UnrealPython compares the reflected definition; the Python bases (mixins included) are compared here,
            # before the class decorator runs, so that a rejected change leaves the Unreal types untouched.
            if not self._have_corresponding_bases(previous, cls):
                self._reject_early(f"the base classes of Unreal type {cls.__qualname__} changed")

            # UnrealPython hands the kept type to the rest of the module, which may change it (an outer class decorator).
            self.unreal_type_states.setdefault(id(previous), (previous, dict(previous.__dict__)))

        return previous

    def _record_compiled_code(self) -> Callable[[], None]:
        """Record the code object that the module's loader compiles while the module re-executes; returns a function that stops recording.

        Functions running that code (or code nested in it) are the functions that the re-execution created. When the
        loader does not compile through a Python get_code, nothing is recorded and no function counts as created.
        """

        spec = self.module.__spec__
        loader_type = type(spec.loader) if spec is not None else type(None)
        get_code = getattr(loader_type, "get_code", None)
        if not isinstance(get_code, types.FunctionType):
            return lambda: None

        previous = loader_type.__dict__.get("get_code", _MISSING)
        name = self.name

        def recording_get_code(loader: Any, fullname: str) -> Any:
            code = get_code(loader, fullname)
            if fullname == name and type(code) is types.CodeType:
                self._record_code(code)
            return code

        type.__setattr__(loader_type, "get_code", recording_get_code)
        return lambda: _restore_class_attribute(loader_type, "get_code", previous)

    def _loaded_code_lineage(self) -> dict[types.CodeType, types.CodeType] | None:
        """Code of the loaded version of the module -> the reloaded code of the same function; None when either version is unknown."""

        if self.lineage_known:
            return self.lineage

        self.lineage_known = True
        record = self.record
        if record is None or self.module_code is None:
            return None

        if record.code is None:
            # A module that was loaded before its source was tracked: its code compiles again to an equal one.
            try:
                record.code = compile(record.text, record.path, "exec", dont_inherit=True)
            except (SyntaxError, ValueError, RecursionError):
                return None

        self.lineage = _code_lineage(record.code, self.module_code)
        return self.lineage

    def _record_code(self, code: types.CodeType) -> None:
        self.module_code = code
        pending = [code]
        while pending:
            current = pending.pop()
            self.code_objects.append(current)
            pending.extend(const for const in current.co_consts if type(const) is types.CodeType)
        self.code_ids = frozenset(map(id, self.code_objects))

    def _add_built(self, cls: type) -> None:
        self.built.append(cls)
        self.built_ids.add(id(cls))

    def _record_failed_class(self, base: type, qualname: str) -> None:
        preexisting = self.session.preexisting_classes
        for cls in type.__subclasses__(base):
            if id(cls) in preexisting or id(cls) in self.built_ids:
                continue

            if cls.__qualname__ == qualname and cls.__dict__.get("__module__") == self.name:
                self._add_built(cls)

    def _on_class_built(self, cls: Any) -> None:
        if not issubclass(type(cls), type) or cls.__dict__.get("__module__") != self.name:
            return

        previous = self.register_class(cls)
        if _is_unreal_type(cls):
            # UnrealPython keeps the previous type; a type without one is added, and must not replace an existing type.
            setattr(cls, _PREVIOUS_TYPE_NAME, previous)

    def _settle_added_unreal_types(self, discard: bool) -> None:
        """Tell UnrealPython whether to keep or discard the Unreal types that the reload added.

        Types that other modules created are kept: they belong to those modules, such as a module imported for the first time.
        """

        added = [(cls, discard) for cls in self.built if _is_unreal_type(cls) and self._previous_class(cls) is None]
        added.extend((cls, False) for cls in self.foreign_types if id(cls) not in self.kept_foreign_ids)
        for cls, discard_type in added:
            setattr(cls, _DISCARD_NAME, discard_type)
            self.session.flagged_types.append(cls)

    def _reject_early(self, reason: str) -> None:
        self.early_reasons.append(reason)
        raise _RestartRequired(reason)

    def _previous_class(self, cls: type) -> type | None:
        """The previous version of a class that re-executing the module created, found by qualified name.

        The classes that the module's globals hold come first; a class that no global holds, such as a class that a
        factory registered elsewhere, is the previous version when it is the only class of the module with that name.
        When the module creates several classes with one name, only the globals that hold them pair them.
        """

        qualname = cls.__qualname__
        if self.created_counts.get(qualname, 0) > 1:
            return None

        if qualname in self.previous_classes:
            previous = self.previous_classes[qualname]
        else:
            candidates = self.session.records[self.name].classes_by_qualname.get(qualname, ())
            previous = candidates[0] if len(candidates) == 1 else None
        return previous if previous is not cls else None

    def _reloaded_classes(self) -> list[type]:
        classes = {id(cls): cls for cls in self.built}
        classes.update((id(cls), cls) for cls in self.final_classes)
        return list(classes.values())

    def _representative_classes(self) -> list[type]:
        """The classes that the re-executed module ends up with, one per qualified name where possible.

        Those are the classes that its globals hold and, for other qualified names, the last class created with it;
        a class that a decorator replaced, such as the class statement's class of a slotted dataclass, is left out.
        """

        final_names = {cls.__qualname__ for cls in self.final_classes}
        superseded = [cls for qualname, cls in self.built_classes.items() if qualname not in final_names]
        return [*self.final_classes, *superseded]

    def _check_unmatched_classes(self) -> None:
        """Reject classes that no global holds and that cannot be matched one to one with their previous versions.

        A factory that registers the classes it makes elsewhere is matched by qualified name, which only works when it
        made exactly one class with that name before and makes exactly one now.
        """

        record = self.session.records[self.name]
        held_names = {cls.__qualname__ for cls in _module_classes(self.new_namespace, self.name)}
        loose: dict[str, list[type]] = {}
        for cls in self.built:
            # A global holding a class with this name holds what a decorator made of the class statement's class.
            if cls.__qualname__ not in held_names:
                loose.setdefault(cls.__qualname__, []).append(cls)

        for qualname, classes in loose.items():
            count = self.created_counts.get(qualname, len(classes))
            if qualname in self.previous_classes:
                # The previous version was held by a global; only one class can take its place.
                existed = 1
            else:
                existed = len(record.classes_by_qualname.get(qualname, ()))
            if existed == 0 or (count == 1 and existed == 1):
                continue

            self._problem(
                f"{qualname}: re-executing the module creates {count} classes with this name that no global holds, where "
                f"{existed} existed, so they cannot be matched with their previous versions"
            )

    def _have_corresponding_bases(self, old: type, new: type) -> bool:
        """Whether a class re-created by this reload has the same bases, in the same order, as before."""

        if len(old.__bases__) != len(new.__bases__):
            return False

        for old_base, new_base in zip(old.__bases__, new.__bases__):
            if old_base is new_base or self.session.previous_of(new_base) is old_base:
                continue

            # A base re-created by this module's reload corresponds to its previous version.
            if new_base.__module__ != self.name or not _is_defined_in(old_base, new_base, self.name):
                return False

        return True

    def _previous_of(self, value: Any) -> Any:
        for mapping in (self.pairs, self.counterparts):
            pair = mapping.get(id(value))
            if pair is not None and pair[0] is value:
                return pair[1]

        return self.session.previous_of(value)

    def _corresponding(self, value: Any) -> Any:
        """The previous version of a value of this reload, also inside tuples, lists, sets, and dictionaries."""

        previous = self._previous_of(value)
        if previous is not value:
            return previous

        value_type = type(value)
        if value_type is tuple:
            return tuple(self._corresponding(item) for item in value)

        if value_type is list:
            return [self._corresponding(item) for item in value]

        if value_type is frozenset:
            return frozenset(self._corresponding(item) for item in value)

        if value_type is dict:
            return {self._corresponding(key): self._corresponding(item) for key, item in value.items()}

        return value

    def _problem(self, reason: str) -> None:
        if reason not in self.problems:
            self.problems.append(reason)

    def _record(self, undo: Callable[..., None], *arguments: Any) -> None:
        self.journal.append((undo, arguments))

    def _set_class_attribute(self, cls: type, key: str, value: Any) -> None:
        self._record(_restore_class_attribute, cls, key, cls.__dict__.get(key, _MISSING))
        setattr(cls, key, value)

    def _set_cell(self, cell: types.CellType, content: Any) -> None:
        self._record(_restore_cell, cell, cell.cell_contents if _cell_is_set(cell) else _MISSING)
        cell.cell_contents = content

    def _update_definitions(self, check_unmatched: bool = True) -> None:
        self.pairs = {}
        self.code_updates = {}
        self.problems = []
        self.merged_classes = []
        self.edited_constants = []
        self.ignored_use_new = []
        self.taken = []
        self.applied_edits = []
        self.replaced = []
        self.kept_containers = []
        self.functions = 0
        self.classes = 0
        self.kept = 0
        self._pair_classes()
        if check_unmatched:
            # A module that stopped early has not bound every class it created to its globals yet.
            self._check_unmatched_classes()

        use_new_names = _use_new_names(self.new_namespace, self.name)
        edited_names = self.edits.names if self.edits is not None else frozenset()
        namespace = self.module.__dict__
        for key, value in self.new_namespace.items():
            if key not in self.old_namespace or _is_dunder(key):
                continue

            old_value = self.old_namespace[key]
            listed = key in use_new_names
            edited = key in edited_names
            if listed or edited:
                # Only data takes the reloaded value; definitions keep their identity.
                if not self._holds_definition(old_value) and not self._holds_definition(value):
                    self._take(key, old_value, value, edited and not listed)
                    continue
                if listed:
                    self.ignored_use_new.append(key)

            resolved = self._resolve(key, key, old_value, value, edited)
            if not self.applying:
                continue

            namespace[key] = resolved
            if resolved is old_value and old_value is not value and not _is_code(old_value):
                self.kept += 1

        # Classes that no global holds, such as classes that a factory registered elsewhere, are updated the same way.
        for cls in self._representative_classes():
            previous = self._previous_class(cls)
            if previous is None or id(cls) in self.pairs or _REJECTED_NAME in cls.__dict__:
                continue

            if _is_unreal_type(cls) and _RELOAD_FUNCTIONS_NAME in cls.__dict__:
                # UnrealPython kept the Unreal type; its Python members come from the re-created class.
                self._merge_class(previous, cls)
            else:
                self._update_class(previous, cls)

        # Unreal types that a factory of another module re-created and UnrealPython kept: their callables run the new code.
        for cls in self.foreign_types:
            kept = cls.__dict__.get(_KEPT_NAME)
            if kept is not None and id(cls) not in self.pairs and _REJECTED_NAME not in cls.__dict__:
                self._merge_class(kept, cls)

        if self.applying:
            self._register_added_definitions()

    def _register_added_definitions(self) -> None:
        """Register the functions and classes that the file adds in the dictionaries, lists, and sets of the module that keep their values.

        The module-level code of the file filled the re-created containers, which are dropped: a handler table that
        a decorator of the module fills, or the subclasses that a base class of the module collects. What the kept
        containers hold otherwise is state and stays as it is.
        """

        for old, new in self.kept_containers:
            if type(old) is dict:
                for key, value in list(new.items()):
                    if not (self._is_added(key) or self._is_added(value)):
                        continue

                    key = self._previous_of(key)
                    previous = old[key] if key in old else _MISSING
                    if previous is not value:
                        self._record(_restore_item, old, key, previous)
                        old[key] = value
            elif type(old) is list:
                for item in list(new):
                    if self._is_added(item) and not any(item is other for other in old):
                        self._record(_remove_item, old, item)
                        old.append(item)
            else:
                for item in list(new):
                    if self._is_added(item) and item not in old:
                        self._record(set.discard, old, item)
                        old.add(item)

    def _is_added(self, value: Any) -> bool:
        """Whether a value is a function or class that re-executing the module created and that has no previous version, or an object that holds such a function."""

        if type(value) is types.FunctionType:
            return id(value.__code__) in self.code_ids and self._previous_of(value) is value

        if issubclass(type(value), type):
            return id(value) not in self.session.preexisting_classes and self._previous_of(value) is value and _class_attribute(value, "__dict__").get("__module__") == self.name

        return any(id(function.__code__) in self.code_ids and self._previous_of(function) is function for function in _held_functions(value))

    def _pair_classes(self) -> None:
        """Pair every re-created class, and the members of re-created enums, with their previous versions."""

        self.counterparts = {}
        for cls in self._reloaded_classes():
            previous = self._previous_class(cls)
            if previous is None:
                continue

            self.counterparts[id(cls)] = (cls, previous)
            if issubclass(cls, enum.Enum) and issubclass(previous, enum.Enum):
                for member_name, member in cls.__members__.items():
                    previous_member = previous.__members__.get(member_name)
                    # An alias names the member of its canonical name, which pairs it.
                    if previous_member is not None and member.name == member_name:
                        self.counterparts[id(member)] = (member, previous_member)

    def _take(self, label: str, old: Any, new: Any, edited: bool) -> None:
        """Note data that takes the reloaded value: it is listed in __reload_use_new__, or the file changed its statement."""

        if old is new:
            return

        self.taken.append((label, old, new))
        if edited:
            self.applied_edits.append(label)

    def _is_instance_pair(self, label: str, old: Any, new: Any) -> bool:
        """Whether ``new`` is an object that re-executing the module created for the name ``label`` in place of ``old``, of the same class.

        That holds for the instances of classes defined in Python, of this module or another, and for
        dictionaries, lists, and sets: objects with an identity of their own. Values such as numbers, strings, and
        tuples are shared freely and never stand for each other. An object that the statement merely looks up, such
        as the result of a function or an attribute of another module, is that object and nothing else.
        """

        new_type = type(new)
        if old is new or issubclass(new_type, (type, enum.Enum)) or _is_weak_proxy(new) or _is_weak_proxy(old):
            return False

        if type(old) is not self._previous_of(new_type):
            return False

        if new_type in (dict, list, set):
            # The namespace of a module is the module, not a value of its own.
            if any(old is namespace or new is namespace for namespace in self._module_namespaces()):
                return False
        elif not _class_attribute(new_type, "__flags__") & _HEAP_TYPE_FLAG:
            return False

        return self._is_created(label, new)

    def _is_created(self, label: str, new: Any) -> bool:
        """Whether re-executing the module created the object that it bound to the name ``label``.

        An instance of a class that the reload created is new. Otherwise the statement tells: a display or
        comprehension creates its dictionary, list, or set, and a call of a class creates an instance, unless that
        instance existed before the batch (a class may hand out objects that it made earlier). An object that the
        garbage collector does not track cannot be told from one that existed before, so it never counts as created.
        """

        new_type = type(new)
        if self._previous_of(new_type) is not new_type or id(new_type) in self.built_ids:
            return True

        construction = self.constructions.of(label) if self.constructions is not None else None
        if construction is None:
            return False

        if construction[0] != "call":
            return new_type in (dict, list, set) and new_type.__name__ == construction[0]

        called: Any = self.new_namespace.get(construction[1], _MISSING)
        if called is _MISSING:
            called = builtins.__dict__.get(construction[1], _MISSING)
        for part in construction[2:]:
            if isinstance(called, types.ModuleType):
                called = called.__dict__.get(part, _MISSING)
            elif issubclass(type(called), type):
                called = _class_attribute(called, "__dict__").get(part, _MISSING)
            else:
                return False
        if called is not new_type:
            return False

        return new_type in (dict, list, set) or (gc.is_tracked(new) and id(new) in self._created_ids())

    def _created_ids(self) -> frozenset[int]:
        """The ids of the objects that the garbage collector started tracking since the batch began.

        Few modules ask, so the objects are listed when the first question comes. The answer holds as long as the
        collector does not run: _reload_module holds it off until the update of the module is decided.
        """

        if self.created_ids is None:
            # One generation at a time: a container built to hold both lists would be young itself, so it would
            # be listed in what it holds, and that cycle would keep every object of the batch alive.
            self.created_ids = frozenset(map(id, gc.get_objects(generation=0))).union(map(id, gc.get_objects(generation=1)))
        return self.created_ids

    def _module_namespaces(self) -> list[dict[str, Any]]:
        if self.module_namespaces is None:
            self.module_namespaces = [module.__dict__ for module in list(sys.modules.values()) if isinstance(module, types.ModuleType)]
        return self.module_namespaces

    def _rebind_importers(self) -> None:
        """Give the modules that imported data of this module by its name the values that the reload took from the file.

        ``from config import SPEED`` copies the value into the importing module, which does not re-execute. Only a
        name that the importing module's source imports from this module is rebound, directly or through a module
        that was rebound itself; a global that merely has the same name and value is left alone.
        """

        pending = [(self.name, label, old, new) for label, old, new in self.taken if "." not in label]
        if not pending:
            return

        modules = [(name, module) for name, module in list(sys.modules.items()) if isinstance(module, types.ModuleType) and module is not self.module]
        while pending:
            source_name, key, old, new = pending.pop()
            for name, module in modules:
                namespace = module.__dict__
                if namespace.get(key, _MISSING) is not old or f"{source_name}.{key}" not in self.session.imported_names(name, module):
                    continue

                self._record(dict.__setitem__, namespace, key, old)
                namespace[key] = new
                pending.append((name, key, old, new))

    def _resolve(self, name: str, label: str, old: Any, new: Any, edited: bool = False) -> Any:
        """Return the object to keep for an entry that exists before and after the reload.

        ``edited`` tells that the file changed the statement that binds the entry.
        """

        if old is new:
            if isinstance(old, type) and old.__module__ == self.name and _is_unreal_type(old):
                built = self.built_classes.get(old.__qualname__)
                if built is not None and built is not old:
                    # UnrealPython kept the Unreal type; its Python members come from the re-created class.
                    self._merge_class(old, built)
            return old

        pair = self.pairs.get(id(new))
        if pair is not None and pair[0] is new:
            # The file binds the name to an object that the reload keeps. When the name held another object and the
            # file did not change its statement, the running program bound it; that is state.
            return pair[1] if pair[1] is old or edited or self.edits is None else old

        # isinstance() looks up __class__ through weak proxies, which raises once their referent is gone.
        if _is_weak_proxy(old) or _is_weak_proxy(new):
            return old

        if self._is_definition(old):
            return self._update_definition(label, old, new, edited)

        if self._is_same_closure(old, new) and self._update_function(old, new, required=False):
            # A closure that the same code of another module made again, such as the wrapper of a decorator that
            # does not copy the name of the function it wraps.
            return old

        if _is_code(old) or _is_code(new):
            return new

        # Without the source of the loaded version, an edit cannot be told from a value set at runtime.
        if self.edits is None and _is_edited_constant(name, old, new):
            self.edited_constants.append(label)
        self._update_held_functions(old, new)
        self._pair_instance(label, old, new)
        if type(old) is type(new) and type(old) in (dict, list, set) and self._is_created(label, new):
            self.kept_containers.append((old, new))
        return old

    def _is_same_closure(self, old: Any, new: Any) -> bool:
        """Whether two functions are closures made by the same code, such as the wrappers that a decorator returns."""

        if type(old) is not types.FunctionType or type(new) is not types.FunctionType or old is new or old.__closure__ is None:
            return False

        return self._is_same_code(old.__code__, new.__code__)

    def _is_same_code(self, old_code: types.CodeType, new_code: types.CodeType) -> bool:
        """Whether two code objects are the code of one nested function: the same, or its code before and after a module of the batch reloaded."""

        if old_code is new_code:
            return True

        update = self.session.code_updates.get(id(old_code))
        return update is not None and update[0] is old_code and update[1] is new_code

    def _update_held_functions(self, old: Any, new: Any) -> None:
        """Make the functions that a kept object holds run the code of the functions that its re-created version holds.

        A decorator may turn a function into an object, which the name then holds; that object is data, which keeps
        its previous value, while the function behind it is a definition of the module. A function that cannot take
        the reloaded code keeps its previous code: the reload is not rejected for it.
        """

        if old is new:
            return

        old_functions = _held_functions(old)
        remaining = _held_functions(new) if old_functions else []
        lineage = self._loaded_code_lineage() if remaining else None
        for old_function in old_functions:
            # The same function: its code in the file follows from the code it runs, or a closure that the same
            # code of another module made. A function that the running program put there has other code.
            expected = lineage.get(_running_code(old_function)) if lineage is not None else None
            for index, new_function in enumerate(remaining):
                if (expected is not None and new_function.__code__ == expected) or self._is_same_code(old_function.__code__, new_function.__code__):
                    del remaining[index]
                    self._update_function(old_function, new_function, required=False)
                    break

    def _pair_instance(self, label: str, old: Any, new: Any) -> None:
        """Pair the object that re-executing the module created for a name with the object that the name keeps.

        The module created an object again, for example a manager that subscribes itself when it is created, or a
        table that it hands to another module; what refers to that object belongs to the object that stays in use.
        """

        if id(new) not in self.pairs and self._is_instance_pair(label, old, new):
            self.pairs[id(new)] = (new, old)

    def _holds_definition(self, value: Any) -> bool:
        return not _is_weak_proxy(value) and self._is_definition(value)

    def _is_definition(self, value: Any) -> bool:
        """Whether a value is a function or class defined by this module, or wraps such a function."""

        if isinstance(value, (types.FunctionType, type)):
            return value.__module__ == self.name

        if isinstance(value, (staticmethod, classmethod, types.MethodType)):
            return self._is_definition(value.__func__)

        if isinstance(value, property):
            return any(accessor is not None and self._is_definition(accessor) for accessor in (value.fget, value.fset, value.fdel))

        wrapped = _wrapped_function(value)
        return wrapped is not None and self._is_definition(wrapped)

    def _update_definition(self, label: str, old: Any, new: Any, edited: bool = False) -> Any:
        """Update a previous definition from the value its name holds after the reload, and return the object to keep.

        The re-created version of the same definition (same qualified name) updates the previous one in place, or
        rejects the reload when that is not possible. A name that now holds another definition is rebound to it;
        both definitions keep their identity.
        """

        if not self._is_definition(new):
            # The name now holds another module's object, or data. Data takes the place of the definition when the
            # file changed the statement; otherwise the running program put the definition there, which is state.
            if _is_code(new) or edited:
                self._take(label, old, new, edited)
                return new
            return old

        if _definition_name(new) != _definition_name(old):
            # The name holds another definition than the file binds it to. When the file did not change the
            # statement, the running program bound the name; that is state.
            return self._rebound_definition(new) if edited or self.edits is None else old

        if _definition_kind(new) != _definition_kind(old):
            reshaped = self._update_changed_kind(old, new)
            if reshaped is _MISSING:
                self._problem(f"{label} changed from a {_definition_kind(old)} to a {_definition_kind(new)}")
                return old
            return reshaped

        if isinstance(old, types.FunctionType):
            self._update_function(old, new)
        elif isinstance(old, type):
            self._update_class(old, new)
        elif isinstance(old, (staticmethod, classmethod, types.MethodType)):
            self._update_function(old.__func__, new.__func__)
        elif isinstance(old, property):
            return self._update_property(old, new)
        else:
            self._update_wrapper(old, new)
        return old

    def _update_changed_kind(self, old: Any, new: Any) -> Any:
        """Update a definition that changed between a function, a static or class method, a property, and a wrapper such as functools.lru_cache.

        The function behind the previous definition keeps its identity and runs the reloaded code; what holds it
        changes. Returns the object that the name holds from now on, or _MISSING when the kinds cannot stand in for
        each other (a class, a bound method).
        """

        if isinstance(old, (type, types.MethodType)) or isinstance(new, (type, types.MethodType)):
            return _MISSING

        old_function = _primary_function(old)
        new_function = _primary_function(new)
        if old_function is None or new_function is None:
            return _MISSING

        if isinstance(new, (types.FunctionType, staticmethod, classmethod, property)):
            if not self._update_function(old_function, new_function):
                return old

            if isinstance(new, types.FunctionType):
                if self.applying and old is not old_function and not isinstance(old, (staticmethod, classmethod, property)):
                    # The wrapper that the name held is no longer in use: what refers to it moves to the function,
                    # and what it cached is stale for whatever still calls it.
                    self.replaced.append((old, old_function))
                    _clear_cache(old)
                return old_function

            if isinstance(new, property):
                getter, setter, deleter = (
                    old_function if accessor is new_function else accessor if accessor is None else self._rebound_definition(accessor)
                    for accessor in (new.fget, new.fset, new.fdel)
                )
                return property(getter, setter, deleter, new.__doc__)

            return type(new)(old_function)

        # A wrapper calls the function it was made for, so the previous function passes its calls on to the wrapper.
        kind = _function_kind(new_function)
        if kind not in _FORWARDING_STATEMENTS:
            return _MISSING

        if self.applying:
            self.functions += 1
            self._forward(old_function, new, kind, {})
            if not isinstance(old, (staticmethod, classmethod, property)):
                # What refers to the previous callable moves to the wrapper, like the name.
                self.replaced.append((old, new))
                if old is not old_function:
                    _clear_cache(old)
        return new

    def _rebound_definition(self, new: Any) -> Any:
        """The object to keep for a name that now holds another definition: its previous version, if it has one."""

        if isinstance(new, (types.FunctionType, type)):
            return self._previous_of(new)

        if isinstance(new, (staticmethod, classmethod)):
            return type(new)(self._previous_of(new.__func__))

        return new

    def _update_class(self, old: type, new: type) -> None:
        if not _is_unreal_type(old) and not _is_unreal_type(new):
            self._merge_class(old, new)
            return

        # A kept Unreal type is the same object before and after the reload.
        self.pairs[id(new)] = (new, old)
        self._problem(
            f"{old.__qualname__} derives from an Unreal type but is not declared with ue.uclass, "
            "ue.ustruct, or ue.uenum, so it cannot keep its identity"
        )

    def _update_wrapper(self, old: Any, new: Any) -> None:
        """Update the function that a wrapper such as functools.lru_cache calls."""

        old_wrapped = _wrapped_function(old)
        new_wrapped = _wrapped_function(new)
        changed = old_wrapped.__code__ != new_wrapped.__code__ or old_wrapped.__defaults__ != new_wrapped.__defaults__
        if self._update_function(old_wrapped, new_wrapped) and self.applying and changed:
            # Results cached by the previous implementation are stale.
            _clear_cache(old)

    def _update_property(self, old: property, new: property) -> property:
        """Update the accessors of a property in place; an added accessor is added, a removed one is kept."""

        accessors: list[Any] = []
        for old_accessor, new_accessor in ((old.fget, new.fget), (old.fset, new.fset), (old.fdel, new.fdel)):
            if old_accessor is None or new_accessor is None:
                accessors.append(old_accessor if new_accessor is None else new_accessor)
            elif old_accessor is new_accessor or not self._is_definition(old_accessor):
                accessors.append(new_accessor)
            elif _definition_name(new_accessor) != _definition_name(old_accessor):
                accessors.append(self._rebound_definition(new_accessor))
            else:
                self._update_function(old_accessor, new_accessor)
                accessors.append(old_accessor)

        if all(accessor is previous for accessor, previous in zip(accessors, (old.fget, old.fset, old.fdel))):
            return old

        return property(*accessors, new.__doc__)

    def _update_function(self, old: types.FunctionType, new: types.FunctionType, required: bool = True) -> bool:
        """Make the previous function object run the re-created function's code; returns whether it can.

        A required update that is not possible rejects the reload. An update that is not required leaves the
        previous function as it is instead.
        """

        if old is new:
            return True

        pair = self.pairs.get(id(new))
        if pair is not None and pair[0] is new:
            return pair[1] is old

        # A function takes the reloaded code in place when that code uses the same closure variables; otherwise it
        # passes its calls on to the reloaded function, and keeps doing so on later reloads.
        in_place = _forward_target(old) is _MISSING and old.__code__.co_freevars == new.__code__.co_freevars
        kind = _function_kind(new)
        if old.__globals__ is not new.__globals__ or (not in_place and kind not in _FORWARDING_STATEMENTS):
            if required:
                self.pairs[id(new)] = (new, old)
                if old.__globals__ is not new.__globals__:
                    self._problem(f"function {old.__qualname__} is now defined by the code of another module")
                else:
                    # An asynchronous generator cannot pass its calls on like other functions.
                    self._problem(
                        f"function {old.__qualname__} uses different closure variables (for example, it started calling super())"
                    )
            return False

        # Recorded first: a function can reach itself through its closure or its attributes.
        self.pairs[id(new)] = (new, old)

        # Decorators describe the function through dunder attributes (__wrapped__, __isabstractmethod__, ...);
        # those follow the definition, while other attributes may hold state set at runtime.
        attributes = dict(new.__dict__)
        previous_wrapped = old.__dict__.get("__wrapped__")
        if previous_wrapped is _forward_target(old):
            # Not a function that the previous one wraps; see _forward.
            previous_wrapped = None
        if _is_function_pair(previous_wrapped, attributes.get("__wrapped__")) and self._update_function(previous_wrapped, attributes["__wrapped__"], required):
            attributes["__wrapped__"] = previous_wrapped

        cell_contents: list[tuple[types.CellType, Any]] = []
        old_cells = dict(zip(old.__code__.co_freevars, old.__closure__ or ())) if _forward_target(old) is _MISSING else {}
        for name, new_cell in zip(new.__code__.co_freevars, new.__closure__ or ()):
            # The previous '__class__' cell, used by super(), already refers to the class kept by the reload.
            old_cell = old_cells.get(name)
            if name == "__class__" or old_cell is None or old_cell is new_cell or not _cell_is_set(new_cell):
                continue

            previous = old_cell.cell_contents if _cell_is_set(old_cell) else None
            content = new_cell.cell_contents
            if _is_function_pair(previous, content):
                # A function that forwards its calls runs the reloaded function with the reloaded closure.
                self._update_function(previous, content, required and in_place)
            elif in_place:
                cell_contents.append((old_cell, content))

        if not self.applying:
            return True

        self.functions += 1
        self._pair_nested_code(_running_code(old), new.__code__)
        if not in_place:
            self._retarget_class_reference(new)
            self._forward(old, _copy_function(new), kind, attributes)
            return True

        # Registrations that other modules made with a functools.singledispatch function live in its closure.
        registrations = _dispatch_registrations(old, new)
        self._record(_restore_function, old, _function_state(old))
        old.__code__ = new.__code__
        old.__defaults__ = new.__defaults__
        old.__kwdefaults__ = new.__kwdefaults__
        old.__doc__ = new.__doc__
        _set_annotation_state(old, _annotation_state(new))
        _set_type_params(old, _type_params(new))
        for key in [key for key in old.__dict__ if _is_dunder(key) and key not in attributes]:
            del old.__dict__[key]
        old.__dict__.update(attributes)
        for old_cell, content in cell_contents:
            self._set_cell(old_cell, content)
        self._keep_dispatch_registrations(old, registrations)
        return True

    def _forward(self, old: types.FunctionType, target: Any, kind: str, attributes: dict[str, Any]) -> None:
        """Make a previous function pass every call on to a callable whose code it cannot take.

        The function keeps its identity, so everything that holds it, engine callbacks included, runs the reloaded
        code. ``target`` is not an object that re-executing the module bound anywhere: the references to those move
        to the previous objects, which would make the function call itself.
        """

        self._record(_restore_function, old, _function_state(old))
        old.__code__ = _forwarding_code(kind, old)
        old.__defaults__ = None
        old.__kwdefaults__ = {_TARGET_NAME: target}
        if isinstance(target, types.FunctionType):
            # The forwarding code has no parameters of its own that these apply to; they describe the function.
            old.__defaults__ = target.__defaults__
            old.__kwdefaults__ = {**(target.__kwdefaults__ or {}), _TARGET_NAME: target}
            old.__doc__ = target.__doc__
            _set_annotation_state(old, _annotation_state(target))
            _set_type_params(old, _type_params(target))
        for key in [key for key in old.__dict__ if _is_dunder(key) and key not in attributes]:
            del old.__dict__[key]
        old.__dict__.update(attributes)
        # inspect.signature() and inspect.getfullargspec() describe the callable that is called; a function that the
        # previous one wraps (functools.wraps) stays its '__wrapped__'.
        signature = _signature(target)
        if signature is not None:
            old.__dict__["__signature__"] = signature
        elif "__wrapped__" not in attributes:
            old.__dict__["__wrapped__"] = target

    def _retarget_class_reference(self, function: types.FunctionType) -> None:
        """Point the '__class__' cell of a reloaded function, used by super(), at the class kept by the reload."""

        freevars = function.__code__.co_freevars
        if "__class__" not in freevars or function.__closure__ is None:
            return

        cell = function.__closure__[freevars.index("__class__")]
        if not _cell_is_set(cell):
            return

        previous = self._previous_of(cell.cell_contents)
        if previous is not cell.cell_contents:
            self._set_cell(cell, previous)

    def _pair_nested_code(self, old_code: types.CodeType, new_code: types.CodeType) -> None:
        """Pair the code of the functions nested in a previous function with their reloaded code.

        Functions that the previous function created before the reload, such as callbacks that are still
        registered, take the reloaded code when it uses the same closure variables and parameters. Nested functions
        are paired by name, where the previous and the reloaded code define equally many functions of that name.
        """

        pending = [(old_code, new_code)]
        while pending:
            old_parent, new_parent = pending.pop()
            if old_parent is new_parent:
                continue

            new_by_name: dict[str, list[types.CodeType]] = {}
            for code in new_parent.co_consts:
                if type(code) is types.CodeType:
                    new_by_name.setdefault(code.co_name, []).append(code)

            old_by_name: dict[str, list[types.CodeType]] = {}
            for code in old_parent.co_consts:
                if type(code) is types.CodeType:
                    old_by_name.setdefault(code.co_name, []).append(code)

            for name, old_codes in old_by_name.items():
                new_codes = new_by_name.get(name, [])
                if len(new_codes) != len(old_codes):
                    continue

                for old_nested, new_nested in zip(old_codes, new_codes):
                    pending.append((old_nested, new_nested))
                    if _takes_code(old_nested, new_nested):
                        self.code_updates[id(old_nested)] = (old_nested, new_nested)

    def _keep_dispatch_registrations(self, function: types.FunctionType, registrations: dict[Any, Any]) -> None:
        """Register again, with an updated functools.singledispatch function, what its previous registry held.

        The registry that re-executing the module filled only holds what the module itself registers.
        """

        if not registrations:
            return

        registry = function.__dict__["registry"]
        register = function.__dict__["register"]
        for cls, implementation in registrations.items():
            if cls not in registry and not any(self._previous_of(registered) is cls for registered in registry):
                register(cls, implementation)

    def _class_change(self, old: type, new: type) -> str | None:
        """Describe why a previous class cannot take the re-created class's members, or return None."""

        if self._previous_of(type(new)) is not type(old):
            return "its metaclass changed"

        # Compared by identity: a metaclass may define its own equality.
        bases = tuple(self._previous_of(base) for base in new.__bases__)
        if len(bases) != len(old.__bases__) or any(base is not old_base for base, old_base in zip(bases, old.__bases__)):
            return "its base classes changed"

        if _declared_slots(old) != _declared_slots(new):
            return "its __slots__ changed"

        # A named tuple stores its fields by position.
        if issubclass(old, tuple) and old.__dict__.get("_fields") != new.__dict__.get("_fields"):
            return "its fields changed"

        # Member values may be objects of this reload (another enum's members); compare what they correspond to.
        if issubclass(old, enum.Enum) and _enum_values(old) != [(name, self._corresponding(value)) for name, value in _enum_values(new)]:
            return "its enum members changed"

        return None

    def _merge_class(self, old: type, new: type) -> None:
        """Update the previous class from the re-created one."""

        pair = self.pairs.get(id(new))
        if pair is not None and pair[0] is new:
            return

        self.pairs[id(new)] = (new, old)
        reason = self._class_change(old, new)
        if reason is not None:
            self._problem(f"class {old.__qualname__}: {reason}")
            self._pair_member_functions(old, new)
            return

        if self.applying:
            self.classes += 1
            self.merged_classes.append(old)
            self._retarget_class_cell(new, old)

        # A kept ue.uclass/ue.ustruct type lists the Python callables behind its UFunctions and _post_init
        # (previous, re-created); UnrealPython only keeps the type when each can be updated in place.
        for previous_function, function in new.__dict__.get(_RELOAD_FUNCTIONS_NAME, ()):
            self._update_function(previous_function, function)

        use_new_names = _use_new_names(new.__dict__, old.__qualname__)
        class_edits = self.edits.of_class(old.__qualname__) if self.edits is not None else None
        edited_names = class_edits.names if class_edits is not None else frozenset()
        old_members = old.__dict__
        for key, value in list(new.__dict__.items()):
            # The descriptors of __slots__ belong to the layout of their class, like the entries that describe it.
            if key in _CLASS_OWN_KEYS or isinstance(value, _UNREAL_DEFINITION_TYPES) or type(value) is types.MemberDescriptorType:
                continue

            if key not in old_members or key == "__doc__":
                if self.applying:
                    self._set_class_attribute(old, key, value)
                continue

            previous = old_members[key]
            label = f"{old.__qualname__}.{key}"
            listed = key in use_new_names
            edited = key in edited_names
            if listed or edited or _follows_class_definition(old, key):
                # Only data takes the reloaded value; definitions keep their identity.
                if not self._holds_definition(previous) and not self._holds_definition(value):
                    if self.applying and value is not previous:
                        self._set_class_attribute(old, key, value)
                    if listed or edited:
                        self._take(label, previous, value, edited and not listed)
                    continue
                if listed:
                    self.ignored_use_new.append(label)

            resolved = self._resolve(key, label, previous, value, edited)
            if self.applying and resolved is not previous:
                self._set_class_attribute(old, key, resolved)

    def _pair_member_functions(self, old: type, new: type) -> None:
        """Pair the functions of a class that the reload cannot update with the previous ones, so that references to them move back."""

        old_members = old.__dict__
        for key, value in new.__dict__.items():
            previous = old_members.get(key)
            if type(previous) is not type(value):
                continue

            for old_function, function in zip(_member_accessors(previous), _member_accessors(value)):
                if _is_function_pair(old_function, function) and old_function is not function:
                    self.pairs.setdefault(id(function), (function, old_function))

    def _retarget_class_cell(self, new: type, old: type) -> None:
        """Point the '__class__' cell shared by the reloaded class's methods at the class they now belong to."""

        for member in list(new.__dict__.values()):
            for function in _member_functions(member):
                freevars = function.__code__.co_freevars
                if "__class__" not in freevars or function.__closure__ is None:
                    continue

                cell = function.__closure__[freevars.index("__class__")]
                if _cell_is_set(cell) and cell.cell_contents is new:
                    self._set_cell(cell, old)

    def _rebase_added_classes(self) -> None:
        """Make the classes that the reload added derive from the classes it kept.

        While the module re-executes, its class statements see the re-created base classes;
        those were updated into the previous classes, which loaded modules keep using.
        """

        for cls in self._representative_classes():
            if self._previous_class(cls) is not None:
                continue

            bases = tuple(self._previous_of(base) for base in cls.__bases__)
            if all(base is current for base, current in zip(bases, cls.__bases__)):
                continue

            previous_bases = cls.__bases__
            try:
                type.__setattr__(cls, "__bases__", bases)
            except TypeError as error:
                ue.LogWarning(f"{_LOG_PREFIX} {cls.__module__}.{cls.__qualname__} keeps deriving from the re-created base classes: {error}")
                continue

            self._record(type.__setattr__, cls, "__bases__", previous_bases)

    def _update_abstract_methods(self) -> None:
        """Recompute the abstract methods of updated abstract base classes and of every class deriving from them."""

        affected: dict[int, type] = {}
        pending = [cls for cls in self.merged_classes if isinstance(cls, abc.ABCMeta)]
        while pending:
            cls = pending.pop()
            if id(cls) not in affected:
                affected[id(cls)] = cls
                pending.extend(type.__subclasses__(cls))

        # Bases first: a class's abstract methods depend on those of its bases.
        for cls in sorted(affected.values(), key=lambda cls: len(cls.__mro__)):
            self._record(_restore_class_attribute, cls, "__abstractmethods__", cls.__dict__.get("__abstractmethods__", _MISSING))
            abc.update_abstractmethods(cls)

    def _remove_reload_markers(self) -> None:
        self.kept_foreign_ids.update(id(cls) for cls in self.foreign_types if _KEPT_NAME in cls.__dict__)
        for cls in [*self.built, *self.foreign_types]:
            for marker in _RELOAD_MARKER_NAMES:
                if marker in cls.__dict__:
                    type.__delattr__(cls, marker)


class _ReferenceUpdate:
    """Updates the references to the objects that a reload batch created.

    A re-created object that has a previous version is replaced by it. An object created by a module whose reload
    did not apply is reverted: a container that referred to that module before it re-executed gets back the entry
    it held then, and other references to such objects are removed. Tuples, bound methods, and weak references
    that refer to these objects are rebuilt.

    :meth:`settle` handles one module right after it re-executed, through the referrers of what it created;
    :meth:`run` handles the whole batch at the end, in two passes over the garbage collector's objects.
    """

    def __init__(self, session: _ReloadSession, updates: list[_ModuleUpdate] | None = None) -> None:
        self.session = session
        self.updates = updates or []
        # id(object) -> the object that replaces it, or _REMOVE
        self.replacements: dict[int, Any] = {}
        # id(object) -> name of the module whose reload did not apply and that created it (or created what a wrapper refers to)
        self.reverted: dict[int, str] = {}
        # ids of the replaced objects that a dictionary may use as a key: not rebuilt wrappers
        self.key_ids: frozenset[int] = frozenset()
        # ids of the classes that the batch created and replaced or discarded; their own entries are left alone
        self.created_class_ids: frozenset[int] = frozenset()
        # ids of the namespaces of loaded modules: an entry is never removed from them, as that would break the module
        self.module_namespace_ids = frozenset(id(module.__dict__) for module in list(sys.modules.values()) if isinstance(module, types.ModuleType))
        # Containers that the update changed
        self.touched: list[Any] = []
        # ids of the reloader's own containers, which the update leaves alone; see _internal_ids
        self.internal_ids: frozenset[int] = frozenset()
        # ids of the objects that the update moved to the classes kept by the reload; see _update_attributes
        self.moved_ids: set[int] = set()
        # ids of the references that existed before the batch and move to an object of the batch; see run and _update_list
        self.superseded: set[int] = set()
        self.references = 0
        self.instances = 0
        # Functions created before the reload that took the reloaded code of the nested function they run
        self.functions = 0
        self.errors = 0

    def settle(self, failed: bool) -> None:
        """Settle the references to what modules' re-execution created; see _ReloadSession.settle.

        A module that did not reload is settled alone, right after it re-executed.
        """

        if not self.updates:
            return

        session = self.session
        name = self.updates[0].name
        pairs = [pair for update in self.updates for pair in (*update.counterparts.values(), *update.pairs.values())]
        for reloaded, previous in pairs:
            if reloaded is not previous:
                self.replacements[id(reloaded)] = previous

        targets: dict[int, Any] = {}
        if failed:
            for key, (obj, module_name) in session.discarded.items():
                if module_name == name:
                    self.reverted[key] = name
                    self.replacements.setdefault(key, _REMOVE)
                    targets[key] = obj
            for reloaded, _ in pairs:
                self.reverted.setdefault(id(reloaded), name)
                targets[id(reloaded)] = reloaded
        else:
            # Classes and enum members: what later modules compare by identity
            for reloaded, _ in pairs:
                if issubclass(type(reloaded), type) or isinstance(reloaded, enum.Enum):
                    targets[id(reloaded)] = reloaded

        classes = [obj for obj in targets.values() if issubclass(type(obj), type)]
        class_ids = frozenset(map(id, classes))
        # The batch's own temporary classes keep their entries; see _update_dict.
        self.created_class_ids = class_ids.union(
            key for key, (obj, _) in [*session.redirects.items(), *session.discarded.items()] if issubclass(type(obj), type)
        )
        previous_classes = {
            id(cls): self.replacements[id(cls)]
            for cls in classes
            if self.replacements.get(id(cls), _REMOVE) is not _REMOVE and not _is_unreal_type(cls) and not issubclass(cls, enum.Enum)
        }
        internal_ids = self._internal_ids()
        if classes and failed:
            # The instances of the re-created classes are reverted with their module, and so are the references to them.
            for referrer in gc.get_referrers(*classes):
                if id(type(referrer)) not in class_ids:
                    continue

                self.reverted[id(referrer)] = name
                self.replacements.setdefault(id(referrer), _REMOVE)
                targets[id(referrer)] = referrer
                previous_class = previous_classes.get(id(type(referrer)))
                if previous_class is not None and self._move_instance(referrer, previous_class):
                    self.instances += 1

        if failed:
            # What the module changed in the containers that referred to it, also without creating anything
            for container, state in session.baselines.get(name, {}).values():
                try:
                    if self._roll_back(container, state, session.records[name]):
                        self.touched.append(container)
                except Exception:
                    self.errors += 1

        if not targets:
            return

        affected = frozenset(self.replacements)
        self.key_ids = affected
        internal_ids = internal_ids | {id(targets), id(classes)}
        self.internal_ids = internal_ids
        for referrer in gc.get_referrers(*targets.values()):
            if id(referrer) in internal_ids or id(referrer) in targets:
                continue

            previous_class = previous_classes.get(id(type(referrer)))
            if previous_class is not None and self._move_instance(referrer, previous_class):
                # An instance of a re-created class of a module that reloaded: it moves to the kept class.
                self.instances += 1

            try:
                if self._update_container(referrer, affected):
                    self.touched.append(referrer)
            except Exception:
                self.errors += 1

    def run(self) -> None:
        session = self.session
        self.superseded = set(session.superseded)
        for key, (_, previous) in session.redirects.items():
            self.replacements[key] = previous
        for key, (_, module_name) in session.discarded.items():
            self.reverted[key] = module_name
            self.replacements.setdefault(key, _REMOVE)

        # Instances of re-created Python classes move to the previous classes; Unreal types and enums have no such instances.
        previous_classes = {
            key: previous
            for key, (reloaded, previous) in session.redirects.items()
            if issubclass(type(reloaded), type) and not _is_unreal_type(reloaded) and not issubclass(reloaded, enum.Enum)
        }
        discarded_classes = {key: module_name for key, (obj, module_name) in session.discarded.items() if issubclass(type(obj), type)}
        self.created_class_ids = frozenset(discarded_classes).union(
            key for key, (reloaded, _) in session.redirects.items() if issubclass(type(reloaded), type)
        )
        discarded_code = session.discarded_code
        code_updates = session.code_updates
        definition_ids = frozenset(self.replacements)
        internal_ids = self._internal_ids()
        self.internal_ids = internal_ids

        # The types whose objects the first pass looks at: most objects are of other types.
        examined_types = {id(types.FunctionType), *map(id, _WRAPPER_TYPES), *discarded_classes, *previous_classes}
        objects = gc.get_objects()
        wrappers: list[Any] = []
        for obj in objects:
            # Only the object's real type is inspected: isinstance() would look up __class__ through
            # weak proxies, which raises for proxies whose referent is gone.
            obj_type = type(obj)
            if id(obj_type) not in examined_types:
                continue

            module_name = discarded_classes.get(id(obj_type))
            if module_name is not None:
                # An instance created by a module whose reload did not apply.
                self.reverted[id(obj)] = module_name
                self.replacements.setdefault(id(obj), _REMOVE)

            previous_class = previous_classes.get(id(obj_type))
            if previous_class is not None and self._move_instance(obj, previous_class):
                self.instances += 1

            if obj_type is types.FunctionType:
                code = discarded_code.get(id(obj.__code__))
                if code is not None:
                    # A function, lambda, or closure created by a module whose reload did not apply.
                    self.reverted.setdefault(id(obj), code[1])
                    self.replacements.setdefault(id(obj), _REMOVE)
                code_update = code_updates.get(id(obj.__code__))
                if code_update is not None and code_update[0] is obj.__code__:
                    # A nested function created before the reload, such as a callback that is still registered.
                    obj.__code__ = code_update[1]
                    self.functions += 1
            elif obj_type in _WRAPPER_TYPES and self._refers_to(obj, definition_ids):
                wrappers.append(obj)

        wrapper_ids: list[int] = []
        for wrapper in wrappers:
            try:
                replacement = self._rebuild(wrapper)
            except Exception:
                self.errors += 1
                continue

            self.replacements[id(wrapper)] = replacement
            wrapper_ids.append(id(wrapper))

        affected = frozenset(self.replacements)
        self.key_ids = affected.difference(wrapper_ids)
        kinds = session.object_kinds
        moved_ids = self.moved_ids
        get_referents = gc.get_referents
        for obj in objects:
            obj_type = type(obj)
            kind = kinds.get(id(obj_type))
            if kind is None:
                kind = _object_kind(obj_type, kinds, session.slot_descriptors)
            if kind < _KIND_DICT:
                continue

            if kind == _KIND_ATTRIBUTES:
                # Most objects: their attributes refer to nothing that the batch created.
                if affected.isdisjoint(map(id, get_referents(obj))) and id(obj) not in moved_ids:
                    continue
            elif id(obj) in internal_ids:
                continue

            try:
                self._update_container(obj, affected, kind)
            except Exception:
                self.errors += 1

    def _internal_ids(self) -> frozenset[int]:
        """The reloader's own containers, which the update must leave alone."""

        session = self.session
        internal: list[Any] = [
            session.__dict__, session.redirects, session.discarded, session.discarded_code, session.preexisting_classes,
            session.baselines, session.records, session.flagged_types, session.created_classes, session.slot_descriptors,
            session.class_dicts, session.pending, session.touched, session.object_kinds, self.__dict__, self.replacements, self.reverted, self.touched,
            self.updates,
        ]
        for record in session.records.values():
            internal.extend((record.__dict__, record.definitions, record.classes, record.classes_by_qualname, record.wrappers, record.containers))
            internal.extend(record.classes_by_qualname.values())
        for baseline in session.baselines.values():
            internal.append(baseline)
            internal.extend(state for _, state in baseline.values())
        for update in [*self.updates, *session.pending]:
            internal.extend(value for value in update.__dict__.values() if type(value) in (list, dict, set))
            internal.append(update.__dict__)
            internal.extend(state for _, state in update.baseline.values())
        return frozenset(map(id, internal))

    def _update_container(self, obj: Any, affected: frozenset[int], kind: int | None = None) -> bool:
        """Update the references that one object holds; returns whether its own storage held any.

        ``kind`` is the kind of the object (see _object_kind), when the caller knows it.
        """

        obj_type = type(obj)
        if kind is None:
            kinds = self.session.object_kinds
            kind = kinds.get(id(obj_type))
            if kind is None:
                kind = _object_kind(obj_type, kinds, self.session.slot_descriptors)

        storage = kind
        if kind & _KIND_ATTRIBUTES:
            self._update_attributes(obj, obj_type, affected)
            storage = kind & ~_KIND_ATTRIBUTES

        if storage == _KIND_DICT:
            return self._update_dict(obj, affected)

        if storage == _KIND_LIST or storage == _KIND_DEQUE:
            return self._update_list(obj, affected)

        if storage == _KIND_SET:
            return self._update_set(obj, affected)

        if storage == _KIND_CELL:
            return self._update_cell(obj)

        if storage == _KIND_FUNCTION:
            return self._update_defaults(obj, affected)

        if storage == _KIND_PARTIAL:
            return self._update_partial(obj)

        if storage == _KIND_SLOTS:
            return self._update_slots(obj, _slot_descriptors(obj_type, self.session.slot_descriptors), affected)

        return False

    def _move_instance(self, obj: Any, cls: type) -> bool:
        """Move an object created by the reload to the class kept by the reload."""

        if not _set_class(obj, cls):
            return False

        self.moved_ids.add(id(obj))
        return True

    def _update_attributes(self, obj: Any, obj_type: type, affected: frozenset[int]) -> None:
        """Update the references in the attributes of an object; see _instance_dict.

        Moving an object to another class makes CPython create the dictionary of its attributes, which a walk
        that started before does not list; the attributes of the moved objects are therefore always looked at.
        """

        if id(obj) not in self.moved_ids and affected.isdisjoint(id(referent) for referent in gc.get_referents(obj) if referent is not obj_type):
            return

        attributes = _instance_dict(obj)
        if attributes is not None and id(attributes) not in self.internal_ids and self._update_dict(attributes, affected):
            self.touched.append(attributes)

    def _update_partial(self, partial: functools.partial[Any]) -> bool:
        """Point a functools.partial at the objects that replace its function and arguments."""

        function = self.replacements.get(id(partial.func), partial.func)
        arguments = tuple(self.replacements.get(id(argument), argument) for argument in partial.args)
        unchanged = function is partial.func and all(argument is previous for argument, previous in zip(arguments, partial.args))
        # A partial cannot drop a reference; one to an object without a previous version is left alone.
        if unchanged or function is _REMOVE or any(argument is _REMOVE for argument in arguments):
            return False

        partial.__setstate__((function, arguments, partial.keywords, partial.__dict__ or None))
        self.references += 1
        return True

    def _refers_to(self, wrapper: Any, ids: frozenset[int]) -> bool:
        wrapper_type = type(wrapper)
        if wrapper_type is tuple:
            return not ids.isdisjoint(map(id, wrapper))

        if wrapper_type is types.MethodType:
            return id(wrapper.__func__) in ids or id(wrapper.__self__) in ids

        target = wrapper()
        return target is not None and id(target) in ids

    def _rebuild(self, wrapper: Any) -> Any:
        """The wrapper rebuilt around the objects that replace those it refers to, or _REMOVE."""

        wrapper_type = type(wrapper)
        parts = _wrapper_parts(wrapper)
        module_name = next((self.reverted[id(part)] for part in parts if id(part) in self.reverted), None)
        if module_name is not None:
            self.reverted[id(wrapper)] = module_name

        replaced_parts = [part for part in parts if id(part) in self.replacements]
        if replaced_parts and all(id(part) in self.superseded for part in replaced_parts):
            self.superseded.add(id(wrapper))

        replaced = [self.replacements.get(id(part), part) for part in parts]
        if any(part is _REMOVE for part in replaced):
            return _REMOVE

        if wrapper_type is tuple:
            return tuple(replaced)

        if wrapper_type is types.MethodType:
            return types.MethodType(replaced[0], replaced[1])

        if wrapper_type is weakref.KeyedRef:
            return weakref.KeyedRef(replaced[0], wrapper.__callback__, wrapper.key)

        return weakref.ref(replaced[0], wrapper.__callback__)

    def _baseline_state(self, module_name: str, container: Any) -> Any:
        """What a container held before the module whose reload did not apply re-executed, or None if it did not refer to that module."""

        baseline = self.session.baselines.get(module_name)
        entry = baseline.get(id(container)) if baseline is not None else None
        return entry[1] if entry is not None and entry[0] is container else None

    def _restored(self, value: Any) -> Any:
        """A value from a baseline, through the replacements made by the modules that did reload; _REMOVE if it was reverted itself."""

        return self.replacements.get(id(value), value)

    def _may_remove(self, container: Any) -> bool:
        """Whether an entry that refers to an object without a previous version may be removed from a container without a baseline."""

        return id(container) not in self.module_namespace_ids

    def _update_dict(self, container: dict[Any, Any], affected: frozenset[int]) -> bool:
        if affected.isdisjoint(map(id, dict.values(container))) and self.key_ids.isdisjoint(map(id, dict.keys(container))):
            return False

        owner = self.session.class_of_dict(container)
        if owner is not None:
            if id(owner) not in self.created_class_ids:
                self._update_class_dict(owner, container)
            return True

        may_remove = self._may_remove(container)
        for key, value in list(dict.items(container)):
            new_key = self.replacements[id(key)] if id(key) in self.key_ids else key
            new_value = self.replacements.get(id(value), value)
            if new_key is key and new_value is value:
                continue

            self.references += 1
            module_name = self.reverted.get(id(key)) or self.reverted.get(id(value))
            if module_name is not None:
                # Restore the entry as it was before that module re-executed; an entry that it added is removed.
                state = self._baseline_state(module_name, container)
                if state is not None:
                    restored = self._restored(state[key]) if new_key is key and dict.__contains__(state, key) else _REMOVE
                    new_key, new_value = key, restored
                elif may_remove:
                    new_value = _REMOVE
                else:
                    # A module's namespace keeps the entry, moved to the previous version when there is one.
                    new_key = key if new_key is _REMOVE else new_key
                    new_value = value if new_value is _REMOVE else new_value

            if new_key is _REMOVE or new_value is _REMOVE:
                del container[key]
            elif new_key is key:
                container[key] = new_value
            else:
                del container[key]
                container[new_key] = new_value
        return True

    def _update_class_dict(self, owner: type, container: dict[Any, Any]) -> None:
        # A class that the batch created (a module imported during the batch) keeps its attributes; only references move.
        may_remove = id(owner) in self.session.preexisting_classes
        for key, value in list(dict.items(container)):
            new_value = self.replacements.get(id(value), value)
            if new_value is value:
                continue

            self.references += 1
            module_name = self.reverted.get(id(value))
            if module_name is not None:
                state = self._baseline_state(module_name, container)
                if state is not None:
                    new_value = self._restored(state[key]) if dict.__contains__(state, key) else _REMOVE
                elif not may_remove and new_value is _REMOVE:
                    continue

            if new_value is _REMOVE:
                type.__delattr__(owner, key)
            else:
                type.__setattr__(owner, key, new_value)

    def _update_list(self, container: Any, affected: frozenset[int]) -> bool:
        """Update the references that a list or a collections.deque holds.

        An entry that the list held before the module re-executed stands for the same registration when the module
        registers it again: the kept object takes the place of a re-created one only as often as the list does not
        hold it already. In the same way, an object of the batch that replaces a previous entry (see
        _ModuleUpdate.commit) and registered itself again is listed once.
        """

        is_deque = issubclass(type(container), collections.deque)
        items = list(collections.deque.__iter__(container) if is_deque else list.__iter__(container))
        if affected.isdisjoint(map(id, items)):
            return False

        # What the previous entries that move to an object of the batch become
        moved: dict[Any, int] = {}
        for item in items:
            if id(item) in self.superseded and self.replacements[id(item)] is not _REMOVE:
                key = _reference_key(self.replacements[id(item)])
                moved[key] = moved.get(key, 0) + 1

        # Indexes of the entries with which such an object registered itself again, and the entries from before the
        # module re-executed by what they are afterwards
        repeated: set[int] = set()
        unmatched = dict(moved)
        held = dict(moved)
        for index, item in enumerate(items):
            if id(item) in affected:
                continue

            key = _reference_key(item)
            if unmatched.get(key, 0) > 0:
                unmatched[key] -= 1
                repeated.add(index)
            else:
                held[key] = held.get(key, 0) + 1

        result: list[Any] = []
        for index, item in enumerate(items):
            if index in repeated:
                self.references += 1
                continue

            replacement = self.replacements.get(id(item), item)
            if replacement is item:
                result.append(item)
                continue

            self.references += 1
            module_name = self.reverted.get(id(item))
            if module_name is None:
                if replacement is _REMOVE:
                    continue

                key = _reference_key(replacement)
                if id(item) in self.superseded:
                    result.append(replacement)
                elif held.get(key, 0) > 0:
                    held[key] -= 1
                else:
                    result.append(replacement)
                continue

            # Put back what the position held before that module re-executed, unless the list holds it already.
            state = self._baseline_state(module_name, container)
            if state is None or index >= len(state) or not self.session.records[module_name].refers_to(state[index]):
                continue

            restored = self._restored(state[index])
            if restored is not _REMOVE and not any(_is_same_reference(restored, other) for other in (*items, *result)):
                result.append(restored)

        if is_deque:
            collections.deque.clear(container)
            collections.deque.extend(container, result)
        else:
            list.__setitem__(container, slice(None), result)
        return True

    def _update_set(self, container: set[Any], affected: frozenset[int]) -> bool:
        items = [item for item in set.__iter__(container) if id(item) in affected]
        if not items:
            return False

        for item in items:
            replacement = self.replacements[id(item)]
            self.references += 1
            container.discard(item)
            # What a module whose reload did not apply added is removed; what it removed comes back from its baseline.
            if id(item) not in self.reverted and replacement is not _REMOVE:
                container.add(replacement)
        return True

    def _update_slots(self, obj: Any, descriptors: tuple[Any, ...], affected: frozenset[int]) -> bool:
        if affected.isdisjoint(map(id, gc.get_referents(obj))):
            return False

        for index, descriptor in enumerate(descriptors):
            value = _slot_value(obj, descriptor)
            if value is _MISSING:
                continue

            replacement = self.replacements.get(id(value), value)
            if replacement is value:
                continue

            self.references += 1
            module_name = self.reverted.get(id(value))
            if module_name is not None:
                state = self._baseline_state(module_name, obj)
                # Without a baseline the slot was empty or held something unrelated to the module; it is emptied.
                previous = state[index] if state is not None else _MISSING
                if previous is _MISSING:
                    descriptor.__delete__(obj)
                    continue

                replacement = self._restored(previous)

            if replacement is _REMOVE:
                descriptor.__delete__(obj)
            else:
                descriptor.__set__(obj, replacement)
        return True

    def _update_cell(self, cell: types.CellType) -> bool:
        if not _cell_is_set(cell):
            return False

        replacement = self.replacements.get(id(cell.cell_contents), _MISSING)
        # A cell cannot drop a reference; one to an object without a previous version is left alone.
        if replacement is _MISSING or replacement is _REMOVE:
            return False

        cell.cell_contents = replacement
        self.references += 1
        return True

    def _update_defaults(self, function: types.FunctionType, affected: frozenset[int]) -> bool:
        defaults = function.__defaults__
        if not defaults or affected.isdisjoint(map(id, defaults)):
            return False

        replaced = [self.replacements.get(id(value), value) for value in defaults]
        function.__defaults__ = tuple(value if replacement is _REMOVE else replacement for value, replacement in zip(defaults, replaced))
        self.references += 1
        return True

    def _related(self, record: _ModuleRecord, value: Any) -> bool:
        """Whether a value belongs to a module: its definitions and instances, or objects its re-execution created."""

        if record.refers_to(value) or self.reverted.get(id(value)) == record.name:
            return True

        return type(value) in _WRAPPER_TYPES and any(self.reverted.get(id(part)) == record.name for part in _wrapper_parts(value))

    def _roll_back(self, container: Any, state: Any, record: _ModuleRecord) -> bool:
        """Roll back what a module whose reload did not apply changed in a container that referred to it; returns whether anything changed.

        Only the entries related to the module are rolled back, so that what modules imported while it re-executed
        registered stays.
        """

        container_type = type(container)
        if issubclass(container_type, dict):
            return self._roll_back_dict(container, state, record)

        if issubclass(container_type, list):
            return self._roll_back_list(container, state, record)

        if issubclass(container_type, set):
            return self._roll_back_set(container, state, record)

        return self._roll_back_slots(container, state, record)

    def _roll_back_dict(self, container: dict[Any, Any], state: dict[Any, Any], record: _ModuleRecord) -> bool:
        owner = self.session.class_of_dict(container)
        changes: list[tuple[Any, Any]] = []
        for key, value in list(dict.items(container)):
            previous = state.get(key, _MISSING) if dict.__contains__(state, key) else _MISSING
            if value is previous:
                continue

            if self._related(record, key) or self._related(record, value) or (previous is not _MISSING and self._related(record, previous)):
                changes.append((key, _REMOVE if previous is _MISSING else self._restored(previous)))
        for key, previous in state.items():
            if not dict.__contains__(container, key) and (self._related(record, key) or self._related(record, previous)):
                changes.append((key, self._restored(previous)))

        for key, value in changes:
            self.references += 1
            if owner is not None:
                if value is _REMOVE:
                    if key in owner.__dict__:
                        type.__delattr__(owner, key)
                else:
                    type.__setattr__(owner, key, value)
            elif value is _REMOVE:
                if dict.__contains__(container, key):
                    del container[key]
            else:
                container[key] = value
        return bool(changes)

    def _roll_back_list(self, container: list[Any], state: list[Any], record: _ModuleRecord) -> bool:
        current = list(list.__iter__(container))
        related_now = [item for item in current if self._related(record, item)]
        related_then = [item for item in state if self._related(record, item)]
        if len(related_now) == len(related_then) and all(item is previous for item, previous in zip(related_now, related_then)):
            return False

        # The positions and repetitions from before the module re-executed, then what others added meanwhile.
        result = [restored for restored in map(self._restored, state) if restored is not _REMOVE]
        result.extend(item for item in current if not self._related(record, item) and not any(item is previous for previous in state))
        container[:] = result
        self.references += 1
        return True

    def _roll_back_set(self, container: set[Any], state: set[Any], record: _ModuleRecord) -> bool:
        current = list(set.__iter__(container))
        added = [item for item in current if self._related(record, item) and item not in state]
        missing = [item for item in state if self._related(record, item) and not set.__contains__(container, item)]
        for item in added:
            container.discard(item)
        for item in missing:
            restored = self._restored(item)
            if restored is not _REMOVE:
                container.add(restored)
        self.references += len(added) + len(missing)
        return bool(added or missing)

    def _roll_back_slots(self, obj: Any, state: tuple[Any, ...], record: _ModuleRecord) -> bool:
        changed = False
        for descriptor, previous in zip(_slot_descriptors(type(obj), self.session.slot_descriptors), state):
            value = _slot_value(obj, descriptor)
            if value is previous or not (self._related(record, value) or self._related(record, previous)):
                continue

            changed = True
            self.references += 1
            restored = _MISSING if previous is _MISSING else self._restored(previous)
            if restored is _MISSING or restored is _REMOVE:
                if value is not _MISSING:
                    descriptor.__delete__(obj)
            else:
                descriptor.__set__(obj, restored)
        return changed


def _modules_of_files(paths: Iterable[str]) -> list[types.ModuleType]:
    """The loaded modules whose source files are in ``paths``."""

    requested_paths = {_normalize_path(str(path)) for path in paths}
    requested_file_names = {os.path.basename(path) for path in requested_paths}
    modules: list[types.ModuleType] = []
    for name, module in list(sys.modules.items()):
        source_path = _module_source_path(name, module)
        # Resolving every loaded module's path is slow; compare file names first.
        if source_path is None or os.path.normcase(os.path.basename(source_path)) not in requested_file_names:
            continue

        if _normalize_path(source_path) in requested_paths and module not in modules:
            modules.append(module)
    return modules


def _install_source_hook() -> None:
    """Make the import system tell which modules it executes from source files; see track_sources."""

    global _source_hook_installed

    if _source_hook_installed:
        return

    _source_hook_installed = True
    loader_type = importlib.machinery.SourceFileLoader
    get_code = loader_type.get_code

    def tracking_get_code(loader: Any, fullname: str) -> Any:
        code = get_code(loader, fullname)
        # A reload records the source itself, once it knows whether the module took it.
        if _active_update is None or _active_update.name != fullname:
            try:
                _remember_source(fullname, loader.get_filename(fullname), code)
            except Exception:
                # Tracking must never make an import fail; the module is reloaded like an untracked one.
                _source_records.pop(fullname, None)
        return code

    type.__setattr__(loader_type, "get_code", tracking_get_code)


def _remember_source(name: str, path: str, code: Any = None) -> None:
    """Record the source, and the code if known, that a module under the tracked directories is executed from."""

    normalized = _normalize_path(path)
    if not any(normalized.startswith(directory + os.sep) for directory in _tracked_directories):
        return

    text = _read_text(normalized)
    if text is None:
        _source_records.pop(name, None)
    else:
        _source_records[name] = _SourceRecord(normalized, text, code if type(code) is types.CodeType else None)


def _read_text(path: str) -> str | None:
    """The text of a source file, decoded the way Python decodes it; None when it cannot be read."""

    try:
        with tokenize.open(path) as source_file:
            return source_file.read()
    except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
        return None


def _source_record(module: types.ModuleType) -> _SourceRecord | None:
    """The source that the loaded version of a module was executed from, if it is tracked."""

    record = _source_records.get(module.__name__)
    source_path = _module_source_path(module.__name__, module)
    if record is None or source_path is None or record.path != _normalize_path(source_path):
        return None

    return record


def _is_modified(module: types.ModuleType) -> bool:
    """Whether the source file of a module differs from the source of its loaded version; True when that is unknown.

    A module whose file is gone is not modified: deleting a file does not unload its module.
    """

    source_path = _module_source_path(module.__name__, module)
    if source_path is None or not os.path.isfile(source_path):
        return False

    record = _source_record(module)
    if record is None:
        return True

    text = _read_text(record.path)
    if text is not None and not text.strip() and record.text.strip():
        # An editor that empties the file before it writes it: the content follows.
        return False

    return text != record.text


def _with_stale_importers(modules: list[types.ModuleType]) -> list[types.ModuleType]:
    """Add the modules whose last reload failed and that import one of the given modules, directly or through each other."""

    result = list(modules)
    names = {module.__name__ for module in result}
    added = bool(names)
    while added:
        added = False
        for name, path in list(_stale_modules.items()):
            module = sys.modules.get(name)
            source_path = _module_source_path(name, module)
            if not isinstance(module, types.ModuleType) or source_path is None or _normalize_path(source_path) != path:
                del _stale_modules[name]
            elif name not in names and not names.isdisjoint(_imported_names(module)):
                result.append(module)
                names.add(name)
                added = True
    return result


def _read_module_source(module: types.ModuleType, sources: dict[str, _ModuleSource], report: ReloadReport) -> bool:
    """Read and compile the source of a module about to reload; returns False, with the error reported, when it does not compile."""

    name = module.__name__
    source_path = _module_source_path(name, module)
    text = _read_text(source_path) if source_path is not None else None
    if source_path is None or text is None:
        # No source file, or one that cannot be read: re-executing the module tells what is wrong, if anything.
        return True

    try:
        tree = ast.parse(text, filename=source_path)
        # The compiler rejects what the parser accepts, such as a return statement outside a function.
        compile(tree, source_path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as error:
        report.failed[name] = "".join(traceback.format_exception_only(type(error), error))
        _stale_modules[name] = _normalize_path(source_path)
        return False

    edits: _Edits | None = None
    constructions: _Constructions | None = None
    statements: _SourceStatements | None = None
    record = _source_record(module)
    try:
        constructions = _scope_constructions(tree.body)
        summary = _scope_summary(tree.body)
        statements = _source_statements(summary)
        if record is not None:
            if record.statements is None:
                record.statements = _source_statements(_scope_summary(ast.parse(record.text).body))
            edits = _source_edits(record.statements, summary, frozenset())
    except (SyntaxError, ValueError, RecursionError):
        # The file reloads like one whose loaded version is unknown.
        edits = None

    sources[name] = _ModuleSource(_normalize_path(source_path), text, _imported_names(module, tree), edits, constructions, statements)
    return True


def _code_lineage(old_code: types.CodeType, new_code: types.CodeType) -> dict[types.CodeType, types.CodeType]:
    """Map the code of every function of a previous version of a module to the code of the same function in the new version.

    Functions are told apart by name and position: the code objects that a code object holds are paired by name
    where both versions hold equally many of that name. Code objects compare by value, so the mapping also finds
    the code of the functions that the import system compiled from the same source.
    """

    lineage: dict[types.CodeType, types.CodeType] = {}
    pending = [(old_code, new_code)]
    while pending:
        old_parent, new_parent = pending.pop()
        new_by_name: dict[str, list[types.CodeType]] = {}
        for code in new_parent.co_consts:
            if type(code) is types.CodeType:
                new_by_name.setdefault(code.co_name, []).append(code)

        old_by_name: dict[str, list[types.CodeType]] = {}
        for code in old_parent.co_consts:
            if type(code) is types.CodeType:
                old_by_name.setdefault(code.co_name, []).append(code)

        for name, old_codes in old_by_name.items():
            new_codes = new_by_name.get(name, [])
            if len(new_codes) == len(old_codes):
                for old_nested, new_nested in zip(old_codes, new_codes):
                    lineage[old_nested] = new_nested
                    pending.append((old_nested, new_nested))
    return lineage


@dataclass
class _Constructions:
    """The names of a module or class body that one statement binds to an object that it creates."""

    names: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """Name -> ("dict",), ("list",), or ("set",) for a display or comprehension, or ("call", *dotted name) for a call of that name."""

    classes: dict[str, _Constructions] = field(default_factory=dict)
    """Class name -> the same for the body of a class of this scope."""

    def of(self, label: str) -> tuple[str, ...] | None:
        """How the statement of the name ``label`` creates its object; ``label`` is a name, or a class attribute as Class.name."""

        *class_names, name = label.split(".")
        scope: _Constructions | None = self
        for class_name in class_names:
            scope = scope.classes.get(class_name) if scope is not None else None
        return scope.names.get(name) if scope is not None else None


def _scope_constructions(body: list[ast.stmt]) -> _Constructions:
    """Find the names that the statements of a module or class body bind to objects that they create."""

    result = _Constructions()
    bound: dict[str, int] = {}
    for statement in body:
        stored, _, classes = _scan_statement(statement)
        for name in stored:
            bound[name] = bound.get(name, 0) + 1
        for node in classes:
            result.classes[node.name] = _scope_constructions(node.body)

        target: ast.expr | None = None
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
        elif isinstance(statement, ast.AnnAssign):
            target = statement.target
        value = statement.value if isinstance(statement, (ast.Assign, ast.AnnAssign)) else None
        construction = _construction_of(value) if value is not None else None
        if isinstance(target, ast.Name) and construction is not None:
            result.names[target.id] = construction

    # A name that several statements bind may hold what any of them made.
    result.names = {name: construction for name, construction in result.names.items() if bound.get(name) == 1}
    return result


def _construction_of(value: ast.expr) -> tuple[str, ...] | None:
    if isinstance(value, (ast.Dict, ast.DictComp)):
        return ("dict",)

    if isinstance(value, (ast.List, ast.ListComp)):
        return ("list",)

    if isinstance(value, (ast.Set, ast.SetComp)):
        return ("set",)

    if not isinstance(value, ast.Call):
        return None

    parts: list[str] = []
    function = value.func
    while isinstance(function, ast.Attribute):
        parts.append(function.attr)
        function = function.value
    if not isinstance(function, ast.Name):
        return None

    return ("call", function.id, *reversed(parts))


@dataclass
class _Binding:
    """How the statements of one scope bind a name."""

    statements: list[str] = field(default_factory=list)
    """What binds the name, in order: the statements, or for a function or class its decorators."""

    changes: list[str] = field(default_factory=list)
    """The statements that change the object that the name holds: assignments to its items and attributes, and calls of its methods."""

    is_data: bool = False
    """Whether one of the statements that bind the name is neither an import nor a function or class definition."""

    loads: set[str] = field(default_factory=set)
    """The names that those statements read."""


@dataclass
class _Edits:
    """The names of a module or class body whose values the file changed since the loaded version."""

    names: frozenset[str] = frozenset()
    """Names whose statements changed, or whose statements read such a name."""

    classes: dict[str, _Edits] = field(default_factory=dict)
    """Class name -> the same for the body of a class of this scope."""

    def of_class(self, qualname: str) -> _Edits | None:
        edits: _Edits | None = self
        for name in qualname.split("."):
            edits = edits.classes.get(name) if edits is not None else None
        return edits


@dataclass
class _ScopeSummary:
    """How the statements of a module or class body bind names, and the same for the classes that the body defines.

    It is made of several objects for every name, so it only lives while a file is compared; see _SourceStatements.
    """

    bindings: dict[str, _Binding] = field(default_factory=dict)
    classes: dict[str, _ScopeSummary] = field(default_factory=dict)


def _scope_summary(body: list[ast.stmt]) -> _ScopeSummary:
    bindings, classes = _scope_bindings(body)
    return _ScopeSummary(bindings, {name: _scope_summary(node.body) for name, node in classes.items()})


@dataclass(slots=True)
class _SourceStatements:
    """The statements that bind and change the names of a module body and of the class bodies in it, as text.

    The next reload compares the file with it. It stays behind for every reloaded module, and a reload walks all
    the objects that the garbage collector tracks, so it is two dictionaries of strings whatever the file holds.
    """

    bound: dict[str, str] = field(default_factory=dict)
    """Label -> the statements that bind the name, one per line. A label is a name, or Class.name for a name of a class body; ``Class.`` stands for the class body itself."""

    changed: dict[str, str] = field(default_factory=dict)
    """Label -> the statements that change the object that the name holds, one per line, for the names that have any."""


def _source_statements(summary: _ScopeSummary) -> _SourceStatements:
    statements = _SourceStatements()
    pending = [("", summary)]
    while pending:
        prefix, scope = pending.pop()
        for name, binding in scope.bindings.items():
            # No statement text holds a line break: see _statement_text.
            statements.bound[prefix + name] = "\n".join(binding.statements)
            if binding.changes:
                statements.changed[prefix + name] = "\n".join(binding.changes)
        for name, nested in scope.classes.items():
            statements.bound[f"{prefix}{name}."] = ""
            pending.append((f"{prefix}{name}.", nested))
    return statements


def _source_edits(old: _SourceStatements, new: _ScopeSummary, inherited: frozenset[str], prefix: str = "") -> _Edits:
    """Compare the statements that bind the names of a module or class body before and after an edit.

    A name counts as changed when the statements that bind it differ, comments and layout aside, and when they
    read a name that changed, in this scope or an enclosing one (``inherited``). The body of a function or class
    does not count for its name: definitions are updated in place. ``prefix`` is the label of the class body
    that ``new`` describes; see _SourceStatements.
    """

    new_bindings = new.bindings
    edited: set[str] = set()
    for name, binding in new_bindings.items():
        previous = old.bound.get(prefix + name)
        if previous is None or previous != "\n".join(binding.statements):
            edited.add(name)
        elif binding.is_data and old.changed.get(prefix + name, "") != "\n".join(binding.changes):
            # The statements that fill a table or set up an object belong to its definition.
            edited.add(name)
    spreading = True
    while spreading:
        spreading = False
        for name, binding in new_bindings.items():
            if name not in edited and not (binding.loads.isdisjoint(edited) and binding.loads.isdisjoint(inherited)):
                edited.add(name)
                spreading = True

    visible = inherited | edited
    classes = {
        name: _source_edits(old, summary, visible, f"{prefix}{name}.")
        for name, summary in new.classes.items()
        if f"{prefix}{name}." in old.bound
    }
    return _Edits(frozenset(edited), classes)


def _scope_bindings(body: list[ast.stmt]) -> tuple[dict[str, _Binding], dict[str, ast.ClassDef]]:
    """How the statements of a module or class body bind names, and the classes that the body defines."""

    bindings: dict[str, _Binding] = {}
    classes: dict[str, ast.ClassDef] = {}
    for statement in body:
        if isinstance(statement, (ast.Import, ast.ImportFrom)):
            # Each name is bound to what it imports; the other names of the statement do not matter to it.
            origin = f"from {'.' * statement.level}{statement.module or ''} " if isinstance(statement, ast.ImportFrom) else ""
            for alias in statement.names:
                imported = alias.name if origin or alias.asname else alias.name.split(".")[0]
                binding = bindings.setdefault((alias.asname or alias.name).split(".")[0], _Binding())
                if f"{origin}import {imported}" not in binding.statements:
                    binding.statements.append(f"{origin}import {imported}")
            continue

        # The body of a function or class does not count, also inside a block: definitions are updated in place.
        stored, changed, nested_classes = _scan_statement(statement)
        for node in nested_classes:
            classes[node.name] = node
        text = _statement_text(statement)
        loads: set[str] = set()
        _collect_loads(statement, frozenset(), loads)
        is_definition = isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for name in stored:
            binding = bindings.setdefault(name, _Binding())
            binding.statements.append(text)
            binding.loads.update(loads)
            binding.is_data = binding.is_data or not is_definition
        for name in changed.difference(stored):
            binding = bindings.setdefault(name, _Binding())
            binding.changes.append(text)
            binding.loads.update(loads.difference((name,)))
    return bindings, classes


def _scan_statement(statement: ast.stmt) -> tuple[set[str], set[str], list[ast.ClassDef]]:
    """What a statement does to the names of its own scope, also inside its blocks (if, for, try, with, match).

    Returns the names that it binds, the names whose objects it changes (by assigning to their items or
    attributes, or by calling their methods), and the classes that it defines.
    """

    stored: set[str] = set()
    changed: set[str] = set()
    classes: list[ast.ClassDef] = []
    pending: list[ast.AST] = [statement]
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stored.add(node.name)
            if isinstance(node, ast.ClassDef):
                classes.append(node)
            continue

        # These have a scope of their own.
        if isinstance(node, (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            continue

        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            stored.add(node.id)
        elif isinstance(node, (ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            changed.update(_base_name(node))
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Attribute):
            changed.update(_base_name(node.value.func))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            stored.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name is not None:
            stored.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            stored.add(node.rest)
        pending.extend(ast.iter_child_nodes(node))
    return stored, changed, classes


def _base_name(node: ast.expr) -> tuple[str, ...]:
    """The name at the start of an attribute or item access such as ``name.attribute[item]``, if it starts with one."""

    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return (node.id,) if isinstance(node, ast.Name) else ()


def _statement_text(node: Any) -> str:
    """Describe a statement without its layout, and without the bodies of the functions and classes that it defines."""

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        # Decorators decide what the name holds; the body is updated in place.
        return f"definition {node.name}({','.join(map(_statement_text, node.decorator_list))})"

    if isinstance(node, ast.AST):
        fields = ",".join(f"{name}={_statement_text(value)}" for name, value in ast.iter_fields(node))
        return f"{type(node).__name__}({fields})"

    if isinstance(node, list):
        return f"[{','.join(map(_statement_text, node))}]"

    return repr(node)


def _collect_loads(node: ast.AST, local_names: frozenset[str], loads: set[str]) -> None:
    """Collect the names of the enclosing scope that a statement reads.

    The parameters of a lambda and the variables of a comprehension are names of their own, and the bodies of
    functions and classes are not read when the statement executes.
    """

    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        evaluated: list[ast.AST] = list(node.decorator_list)
        if isinstance(node, ast.ClassDef):
            evaluated.extend(node.bases)
            evaluated.extend(keyword.value for keyword in node.keywords)
        else:
            evaluated.extend(node.args.defaults)
            evaluated.extend(default for default in node.args.kw_defaults if default is not None)
        for child in evaluated:
            _collect_loads(child, local_names, loads)
        return

    if isinstance(node, ast.Lambda):
        arguments = node.args
        parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs, *filter(None, (arguments.vararg, arguments.kwarg))]
        for default in (*arguments.defaults, *filter(None, arguments.kw_defaults)):
            _collect_loads(default, local_names, loads)
        _collect_loads(node.body, local_names.union(parameter.arg for parameter in parameters), loads)
        return

    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        variables = {target.id for generator in node.generators for target in ast.walk(generator.target) if isinstance(target, ast.Name)}
        local_names = local_names.union(variables)

    if isinstance(node, ast.Name):
        if isinstance(node.ctx, ast.Load) and node.id not in local_names:
            loads.add(node.id)
        return

    for child in ast.iter_child_nodes(node):
        _collect_loads(child, local_names, loads)


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _last_line(error: str) -> str:
    lines = error.strip().splitlines()
    return lines[-1].strip() if lines else error


def _retire(cls: type) -> None:
    key = id(cls)

    def forget(reference: weakref.ReferenceType[type]) -> None:
        if _retired_classes.get(key) is reference:
            del _retired_classes[key]

    _retired_classes[key] = weakref.ref(cls, forget)


def _is_retired(cls: type) -> bool:
    reference = _retired_classes.get(id(cls))
    return reference is not None and reference() is cls


def _class_attribute(cls: type, name: str) -> Any:
    # Bypasses a metaclass __getattribute__: the walks over every class in the process must not run user code.
    return type.__getattribute__(cls, name)


def _class_dict_of(cls: type) -> dict[str, Any] | None:
    """The dictionary behind a class's __dict__ proxy."""

    mapping = _class_attribute(cls, "__dict__")
    if type(mapping) is not types.MappingProxyType:
        return None

    for referent in gc.get_referents(mapping):
        if type(referent) is dict:
            return referent
    return None


def _is_weak_proxy(value: Any) -> bool:
    return issubclass(type(value), (weakref.ProxyType, weakref.CallableProxyType))


def _wrapper_parts(wrapper: Any) -> tuple[Any, ...]:
    """The objects that a tuple, bound method, or weak reference refers to."""

    wrapper_type = type(wrapper)
    if wrapper_type is tuple:
        return wrapper

    if wrapper_type is types.MethodType:
        return (wrapper.__func__, wrapper.__self__)

    target = wrapper()
    return () if target is None else (target,)


def _reference_key(value: Any) -> Any:
    """A key that two references share when they refer to the same objects; see _is_same_reference."""

    value_type = type(value)
    if value_type is tuple:
        return (tuple, *map(id, value))

    if value_type is types.MethodType:
        return (types.MethodType, id(value.__func__), id(value.__self__))

    if value_type is weakref.ReferenceType or value_type is weakref.KeyedRef:
        return (value_type, id(value()))

    return id(value)


def _is_same_reference(value: Any, other: Any) -> bool:
    """Whether two references refer to the same objects: the same object, or wrappers around the same objects."""

    if value is other:
        return True

    value_type = type(value)
    if value_type is not type(other):
        return False

    if value_type is tuple:
        return len(value) == len(other) and all(item is other_item for item, other_item in zip(value, other))

    if value_type is types.MethodType:
        return value.__func__ is other.__func__ and value.__self__ is other.__self__

    if value_type is weakref.ReferenceType or value_type is weakref.KeyedRef:
        return value() is other()

    return False


def _slot_descriptors(cls: type, cache: dict[int, tuple[Any, ...]]) -> tuple[Any, ...]:
    """The member descriptors of the __slots__ that Python classes in a class's MRO declare; cached by class id.

    Types defined in C, such as functools.partial, expose member descriptors too, which may be read-only; only a
    class that declares __slots__ is a class defined in Python whose members can be assigned.
    """

    descriptors = cache.get(id(cls))
    if descriptors is None:
        found: list[Any] = []
        for klass in _class_attribute(cls, "__mro__"):
            members = _class_attribute(klass, "__dict__")
            if _class_attribute(klass, "__flags__") & _HEAP_TYPE_FLAG and "__slots__" in members:
                found.extend(value for value in members.values() if type(value) is types.MemberDescriptorType)
        descriptors = tuple(found)
        cache[id(cls)] = descriptors
    return descriptors


def _object_kind(cls: type, cache: dict[int, int], slot_cache: dict[int, tuple[Any, ...]]) -> int:
    """Where objects of a class hold references that a reload may update; cached by class id."""

    if issubclass(cls, type):
        kind = _KIND_TYPE
    elif cls in _WRAPPER_TYPES:
        kind = _KIND_WRAPPER
    elif issubclass(cls, dict):
        kind = _KIND_DICT
    elif issubclass(cls, list):
        kind = _KIND_LIST
    elif issubclass(cls, set):
        kind = _KIND_SET
    elif cls is types.CellType:
        kind = _KIND_CELL
    elif cls is types.FunctionType:
        kind = _KIND_FUNCTION
    elif cls is functools.partial:
        kind = _KIND_PARTIAL
    elif issubclass(cls, collections.deque):
        kind = _KIND_DEQUE
    elif _slot_descriptors(cls, slot_cache):
        kind = _KIND_SLOTS
    else:
        kind = _KIND_OTHER
    if _holds_attributes(cls):
        kind |= _KIND_ATTRIBUTES
    cache[id(cls)] = kind
    return kind


def _holds_attributes(cls: type) -> bool:
    """Whether objects of a class keep attributes in an instance dictionary that is not listed on its own.

    That is the case for the instances of classes defined in Python. Classes and modules are left out: their
    dictionaries are handled as such. So are the types defined in C that have room for attributes without a
    ``__dict__`` to reach them, such as typing.TypeVar.
    """

    if not _class_attribute(cls, "__flags__") & _HEAP_TYPE_FLAG or _class_attribute(cls, "__dictoffset__") == 0:
        return False

    if issubclass(cls, (type, types.ModuleType)):
        return False

    return any("__dict__" in _class_attribute(klass, "__dict__") for klass in _class_attribute(cls, "__mro__"))


def _instance_dict(obj: Any) -> dict[str, Any] | None:
    """The dictionary of an object's attributes, read without running the object's own attribute lookup.

    CPython keeps the attributes inside the object until this dictionary is asked for, so the garbage collector
    lists no dictionary for them before; the object itself refers to the attribute values.
    """

    try:
        attributes = object.__getattribute__(obj, "__dict__")
    except AttributeError:
        # A type defined in C that gives no access to the attributes of its objects
        return None

    return attributes if issubclass(type(attributes), dict) else None


def _containers_of(obj: Any, obj_type: type, kind: int, reference_ids: frozenset[int], class_ids: frozenset[int]) -> list[Any]:
    """The containers that an object consists of: the object, and the dictionary of its attributes if they refer to the given objects or to instances of the given classes."""

    containers = [obj] if kind & ~_KIND_ATTRIBUTES in _CONTAINER_KINDS else []
    if kind & _KIND_ATTRIBUTES:
        # The referents of an object include its type, which is not an attribute.
        referents = [referent for referent in gc.get_referents(obj) if referent is not obj_type]
        if not reference_ids.isdisjoint(map(id, referents)) or not class_ids.isdisjoint(map(id, map(type, referents))):
            attributes = _instance_dict(obj)
            if attributes is not None:
                containers.append(attributes)
    return containers


def _slot_value(obj: Any, descriptor: Any) -> Any:
    try:
        return descriptor.__get__(obj, type(obj))
    except AttributeError:
        return _MISSING


def _registry_ids() -> set[int]:
    """The ids of the objects that can serve as registries: module namespaces, and what modules' globals and classes hold."""

    ids: set[int] = set()
    for module in list(sys.modules.values()):
        if not issubclass(type(module), types.ModuleType):
            continue

        namespace = module.__dict__
        ids.add(id(namespace))
        for value in list(namespace.values()):
            if issubclass(type(value), type):
                class_dict = _class_dict_of(value)
                if class_dict is not None:
                    ids.add(id(class_dict))
                    ids.update(map(id, list(class_dict.values())))
            else:
                ids.add(id(value))
    return ids


def _container_references(obj: Any, kind: int, reference_ids: frozenset[int], class_ids: frozenset[int], slot_cache: dict[int, tuple[Any, ...]]) -> list[Any] | None:
    """What a dictionary, list, set, or object with __slots__ holds, if it refers to the given objects or to instances of the given classes.

    ``kind`` tells which of those the object is; see _object_kind.
    """

    if kind == _KIND_DICT:
        values = dict.values(obj)
        if (
            reference_ids.isdisjoint(map(id, values))
            and (not class_ids or class_ids.isdisjoint(map(id, map(type, values))))
            and reference_ids.isdisjoint(map(id, dict.keys(obj)))
        ):
            return None
        return [*dict.keys(obj), *values]

    if kind == _KIND_LIST:
        references = list(list.__iter__(obj))
    elif kind == _KIND_SET:
        references = list(set.__iter__(obj))
    else:
        obj_type = type(obj)
        if not _slot_descriptors(obj_type, slot_cache):
            return None
        # The referents of an object with __slots__ include its type, which is not a registration.
        references = [referent for referent in gc.get_referents(obj) if referent is not obj_type]

    if reference_ids.isdisjoint(map(id, references)) and (not class_ids or class_ids.isdisjoint(map(id, map(type, references)))):
        return None
    return references


def _container_state(container: Any, slot_cache: dict[int, tuple[Any, ...]]) -> Any:
    """A copy of what a dictionary, list, set, or object with __slots__ holds, read from its built-in storage."""

    container_type = type(container)
    if issubclass(container_type, dict):
        return dict.copy(container)

    if issubclass(container_type, list):
        return list(list.__iter__(container))

    if issubclass(container_type, set):
        return set(set.__iter__(container))

    return tuple(_slot_value(container, descriptor) for descriptor in _slot_descriptors(container_type, slot_cache))


def _restore_class_attribute(cls: type, key: str, previous: Any) -> None:
    # Bypasses the metaclass: this restores what the class held.
    if previous is not _MISSING:
        type.__setattr__(cls, key, previous)
    elif key in cls.__dict__:
        type.__delattr__(cls, key)


def _restore_class_namespace(cls: type, state: dict[str, Any]) -> None:
    """Give a class back the entries it held, undoing what code run while its module re-executed changed."""

    current = dict(cls.__dict__)
    changed = [key for key in current if key not in state]
    changed.extend(key for key, value in state.items() if current.get(key, _MISSING) is not value)
    for key in changed:
        try:
            _restore_class_attribute(cls, key, state.get(key, _MISSING))
        except (AttributeError, TypeError) as error:
            ue.LogWarning(f"{_LOG_PREFIX} Could not restore {cls.__module__}.{cls.__qualname__}.{key}: {error}")


def _restore_item(container: dict[Any, Any], key: Any, previous: Any) -> None:
    if previous is _MISSING:
        container.pop(key, None)
    else:
        container[key] = previous


def _remove_item(container: list[Any], item: Any) -> None:
    """Remove the last entry of a list that is the given object."""

    for index in range(len(container) - 1, -1, -1):
        if container[index] is item:
            del container[index]
            return


def _clear_cache(wrapper: Any) -> None:
    """Drop what a wrapper such as functools.lru_cache cached, if it caches."""

    cache_clear = inspect.getattr_static(type(wrapper), "cache_clear", None)
    if callable(cache_clear):
        cache_clear(wrapper)


def _signature(target: Any) -> inspect.Signature | None:
    """The signature of a callable, or None when it has none; annotations that cannot be computed yet stay references."""

    options: dict[str, Any] = {}
    if _LAZY_ANNOTATIONS:
        # Since Python 3.14; the name of an annotation may not be defined yet.
        options["annotation_format"] = importlib.import_module("annotationlib").Format.FORWARDREF
    try:
        return inspect.signature(target, **options)
    except Exception:
        return None


def _restore_cell(cell: types.CellType, previous: Any) -> None:
    if previous is not _MISSING:
        cell.cell_contents = previous
    elif _cell_is_set(cell):
        del cell.cell_contents


def _function_state(function: types.FunctionType) -> tuple[Any, ...]:
    """What a reload replaces in a function that it updates in place; see _restore_function."""

    return (
        function.__code__,
        function.__defaults__,
        function.__kwdefaults__,
        function.__doc__,
        dict(function.__dict__),
        _annotation_state(function),
        _type_params(function),
    )


def _restore_function(function: types.FunctionType, state: tuple[Any, ...]) -> None:
    code, defaults, kwdefaults, doc, attributes, annotations, type_params = state
    function.__code__ = code
    function.__defaults__ = defaults
    function.__kwdefaults__ = kwdefaults
    function.__doc__ = doc
    function.__dict__.clear()
    function.__dict__.update(attributes)
    _set_annotation_state(function, annotations)
    _set_type_params(function, type_params)


def _copy_function(function: types.FunctionType) -> types.FunctionType:
    """A function object of its own that runs the same code with the same closure; see _ModuleUpdate._forward."""

    copy = types.FunctionType(function.__code__, function.__globals__, function.__name__, function.__defaults__, function.__closure__)
    copy.__kwdefaults__ = function.__kwdefaults__
    copy.__qualname__ = function.__qualname__
    copy.__module__ = function.__module__
    copy.__doc__ = function.__doc__
    copy.__dict__.update(function.__dict__)
    _set_annotation_state(copy, _annotation_state(function))
    _set_type_params(copy, _type_params(function))
    return copy


def _function_kind(function: types.FunctionType) -> str:
    flags = function.__code__.co_flags
    if flags & inspect.CO_ASYNC_GENERATOR:
        return "async generator"

    if flags & inspect.CO_COROUTINE:
        return "coroutine"

    return "generator" if flags & inspect.CO_GENERATOR else "function"


def _forwarding_code(kind: str, function: types.FunctionType) -> types.CodeType:
    """Code for a function that passes its calls on to the callable in its _TARGET_NAME parameter.

    The code names as many closure variables as the function has, without using them, so that the function can
    take it.
    """

    count = len(function.__closure__ or ())
    code = _forwarding_codes.get((kind, count))
    if code is None:
        cells = [f"cell{index}" for index in range(count)]
        lines = [
            f"def make({', '.join(cells)}):",
            f"    {'async ' if kind == 'coroutine' else ''}def forward(*args, {_TARGET_NAME}, **kwargs):",
            # Never executed: a closure variable of the previous function may be unset.
            f"        if False: [{', '.join(cells)}]",
            f"        {_FORWARDING_STATEMENTS[kind]}",
            "    return forward",
        ]
        namespace: dict[str, Any] = {}
        exec(compile("\n".join(lines), _FORWARDING_FILENAME, "exec"), namespace)
        code = namespace["make"](*cells).__code__
        _forwarding_codes[(kind, count)] = code
    return code.replace(co_name=function.__name__, co_qualname=function.__qualname__)


def _forward_target(function: types.FunctionType) -> Any:
    """The callable that a function passes its calls on to, or _MISSING for a function that runs its own code."""

    if function.__code__.co_filename != _FORWARDING_FILENAME or not function.__kwdefaults__:
        return _MISSING

    return function.__kwdefaults__.get(_TARGET_NAME, _MISSING)


def _running_code(function: types.FunctionType) -> types.CodeType:
    """The code that calling a function runs, also when the function passes its calls on to another function."""

    target = _forward_target(function)
    return target.__code__ if isinstance(target, types.FunctionType) else function.__code__


def _takes_code(old: types.CodeType, new: types.CodeType) -> bool:
    """Whether a function running one code can take another: the same closure variables and the same parameters."""

    def parameters(code: types.CodeType) -> tuple[Any, ...]:
        count = code.co_argcount + code.co_kwonlyargcount + bool(code.co_flags & inspect.CO_VARARGS) + bool(code.co_flags & inspect.CO_VARKEYWORDS)
        return (code.co_argcount, code.co_posonlyargcount, code.co_kwonlyargcount, code.co_varnames[:count])

    return old.co_freevars == new.co_freevars and parameters(old) == parameters(new)


def _annotation_state(function: types.FunctionType) -> tuple[Any, Any]:
    """A function's annotations as (function that computes them, annotations), without computing them.

    Since Python 3.14 annotations are computed on demand, which may raise for names that are not defined yet.
    """

    annotate = function.__annotate__ if _LAZY_ANNOTATIONS else None
    return (annotate, None) if annotate is not None else (None, function.__annotations__)


def _set_annotation_state(function: types.FunctionType, state: tuple[Any, Any]) -> None:
    annotate, annotations = state
    if annotate is not None:
        function.__annotate__ = annotate
    else:
        function.__annotations__ = annotations


def _type_params(function: types.FunctionType) -> Any:
    # Functions have type parameters since Python 3.12.
    return function.__type_params__ if hasattr(function, "__type_params__") else _MISSING


def _set_type_params(function: types.FunctionType, type_params: Any) -> None:
    if type_params is not _MISSING:
        function.__type_params__ = type_params


def _definition_function(value: Any) -> types.FunctionType | None:
    """The function that a function, method, static or class method, or wrapper such as functools.lru_cache runs."""

    if isinstance(value, types.FunctionType):
        return value

    if isinstance(value, (staticmethod, classmethod, types.MethodType)):
        return value.__func__ if isinstance(value.__func__, types.FunctionType) else None

    return _wrapped_function(value)


def _primary_function(value: Any) -> types.FunctionType | None:
    """The function that a definition stands for: the function itself, the one that a static or class method or a wrapper calls, or the first accessor of a property."""

    if isinstance(value, property):
        return next((accessor for accessor in (value.fget, value.fset, value.fdel) if isinstance(accessor, types.FunctionType)), None)

    return _definition_function(value)


def _definition_name(value: Any) -> str | None:
    """The qualified name of the class or function that a definition stands for."""

    if isinstance(value, type):
        return value.__qualname__

    if isinstance(value, property):
        accessor = next((accessor for accessor in (value.fget, value.fset, value.fdel) if accessor is not None), None)
        return _definition_name(accessor) if accessor is not None else None

    function = _definition_function(value)
    return function.__qualname__ if function is not None else None


def _definition_kind(value: Any) -> str:
    if isinstance(value, type):
        return "class"

    if isinstance(value, types.FunctionType):
        return "function"

    if isinstance(value, types.MethodType):
        return "bound method"

    return type(value).__name__


def _set_class(obj: Any, cls: type) -> bool:
    """Move an object created by the reload to the class kept by the reload."""

    # Class objects created with a metaclass defined by the reloaded module are instances of it too.
    set_attribute = type.__setattr__ if issubclass(type(obj), type) else object.__setattr__
    try:
        set_attribute(obj, "__class__", cls)
    except TypeError:
        # The layouts differ; the object keeps the class it was created with.
        return False

    return True


def _module_classes(namespace: Mapping[str, Any], module_name: str) -> list[type]:
    """The distinct classes defined by a module that its globals hold, directly or nested in other such classes."""

    classes: dict[int, type] = {}
    pending = [value for value in namespace.values() if issubclass(type(value), type)]
    while pending:
        cls = pending.pop()
        if id(cls) in classes or cls.__module__ != module_name:
            continue

        classes[id(cls)] = cls
        pending.extend(value for value in cls.__dict__.values() if issubclass(type(value), type))

    return list(classes.values())


def _index_by_qualname(classes: Iterable[type]) -> dict[str, type | None]:
    """Index classes by qualified name; a name shared by several classes (made by a factory, say) maps to None."""

    index: dict[str, type | None] = {}
    for cls in classes:
        qualname = cls.__qualname__
        index[qualname] = None if qualname in index else cls
    return index


def _is_unreal_type(cls: type) -> bool:
    return issubclass(cls, (ue.WrapperBase, ue.EnumBase))


def _is_defined_in(old: Any, new: Any, module_name: str) -> bool:
    return old.__module__ == module_name and old.__qualname__ == new.__qualname__


def _is_function_pair(old: Any, new: Any) -> bool:
    return (
        isinstance(old, types.FunctionType)
        and isinstance(new, types.FunctionType)
        and old.__qualname__ == new.__qualname__
    )


def _held_functions(value: Any) -> list[types.FunctionType]:
    """The functions that an object holds: those it refers to, directly or in the dictionary of its attributes.

    Containers are left out; what they hold is data of its own.
    """

    if not gc.is_tracked(value) or _is_weak_proxy(value):
        return []

    value_type = type(value)
    if issubclass(value_type, (type, types.ModuleType, types.FunctionType, dict, list, set, frozenset, tuple)):
        return []

    # The attributes are read from their dictionary first: whether the object itself refers to their values depends
    # on whether that dictionary was asked for before. What else the object refers to follows, such as the
    # function of a functools.partial.
    attributes = _instance_dict(value) if _holds_attributes(value_type) else None
    held: list[Any] = list(dict.values(attributes)) if attributes is not None else []
    held.extend(referent for referent in gc.get_referents(value) if referent is not attributes and referent is not value_type)
    functions: dict[int, types.FunctionType] = {}
    for item in held:
        if type(item) is types.FunctionType:
            functions[id(item)] = item
        elif type(item) is dict and item is not attributes:
            functions.update((id(entry), entry) for entry in item.values() if type(entry) is types.FunctionType)
    return list(functions.values())


def _dispatch_registrations(old: types.FunctionType, new: types.FunctionType) -> dict[Any, Any]:
    """What the registry of a functools.singledispatch function holds, when a reload updates that function in place."""

    registry = old.__dict__.get("registry")
    if not isinstance(registry, types.MappingProxyType) or not isinstance(new.__dict__.get("registry"), types.MappingProxyType):
        return {}

    if not callable(new.__dict__.get("register")):
        return {}

    # The implementation for object is the function itself.
    return {cls: implementation for cls, implementation in registry.items() if cls is not object}


def _follows_class_definition(cls: type, key: str) -> bool:
    """Whether a class entry that holds data describes the class definition rather than state.

    That is the case for the names starting and ending with double underscores, such as __match_args__, and for
    the defaults of a named tuple.
    """

    return _is_dunder(key) or (key == "_field_defaults" and issubclass(cls, tuple))


def _wrapped_function(value: Any) -> types.FunctionType | None:
    if issubclass(type(value), (types.FunctionType, type)) or _is_weak_proxy(value):
        return None

    # Looked up without the object's own attribute lookup: a __getattr__ may raise anything for an unknown name.
    wrapped = inspect.getattr_static(value, "__wrapped__", None)
    return wrapped if isinstance(wrapped, types.FunctionType) else None


def _member_accessors(member: Any) -> tuple[Any, ...]:
    """The callables of a class member by position: the function, the static or class method's function, or the property's accessors."""

    if isinstance(member, types.FunctionType):
        return (member,)

    if isinstance(member, (staticmethod, classmethod)):
        return (member.__func__,)

    if isinstance(member, property):
        return (member.fget, member.fset, member.fdel)

    return ()


def _member_functions(member: Any) -> list[types.FunctionType]:
    if isinstance(member, types.FunctionType):
        return [member]

    if isinstance(member, (staticmethod, classmethod)) and isinstance(member.__func__, types.FunctionType):
        return [member.__func__]

    if isinstance(member, property):
        return [accessor for accessor in (member.fget, member.fset, member.fdel) if isinstance(accessor, types.FunctionType)]

    return []


def _cell_is_set(cell: types.CellType) -> bool:
    try:
        cell.cell_contents
    except ValueError:
        return False

    return True


def _declared_slots(cls: type) -> tuple[str, ...] | None:
    slots = cls.__dict__.get("__slots__")
    if slots is None:
        return None

    return (slots,) if isinstance(slots, str) else tuple(slots)


def _enum_values(cls: type[enum.Enum]) -> list[tuple[str, Any]]:
    return [(name, member.value) for name, member in cls.__members__.items()]


def _use_new_names(namespace: Mapping[str, Any], owner: str) -> frozenset[str]:
    value = namespace.get(_USE_NEW_NAME)
    if value is None:
        return frozenset()

    if isinstance(value, str):
        return frozenset((value,))

    if isinstance(value, (list, tuple, set, frozenset)) and all(isinstance(item, str) for item in value):
        return frozenset(value)

    ue.LogWarning(f"{_LOG_PREFIX} {owner}.{_USE_NEW_NAME} must be a string or a sequence of strings.")
    return frozenset()


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


# What a name holds when it holds code rather than data. An object that merely binds like a method (one that
# defines __get__, such as functools.partial or a command object made by a decorator) is data: it has an identity
# and state of its own.
_CODE_TYPES = (
    type,
    types.ModuleType,
    types.FunctionType,
    types.BuiltinFunctionType,
    types.MethodType,
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
    types.MethodWrapperType,
    types.ClassMethodDescriptorType,
    types.GetSetDescriptorType,
    types.MemberDescriptorType,
    property,
    staticmethod,
    classmethod,
)


def _is_code(value: Any) -> bool:
    return isinstance(value, _CODE_TYPES)


def _is_edited_constant(name: str, old_value: Any, new_value: Any) -> bool:
    # Only UPPER_CASE names are treated as constants: other names usually hold state
    # whose runtime value is expected to differ from the file.
    return (
        name.isupper()
        and isinstance(old_value, _CONSTANT_TYPES)
        and isinstance(new_value, _CONSTANT_TYPES)
        and old_value != new_value
    )


def _remove_cached_bytecode(module: types.ModuleType) -> None:
    # The bytecode cache is validated by source mtime (in whole seconds) and size,
    # so a quick edit that keeps the file size would otherwise load stale code.
    cached_path = module.__dict__.get("__cached__")
    if not isinstance(cached_path, str) or not os.path.isfile(cached_path):
        return

    try:
        os.remove(cached_path)
    except OSError as error:
        ue.LogWarning(f"{_LOG_PREFIX} Could not remove cached bytecode {cached_path}: {error}")


def _normalize_path(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _module_source_path(name: str, module: Any) -> str | None:
    if name == "__main__" or not isinstance(module, types.ModuleType):
        return None

    file_path = module.__dict__.get("__file__")
    if isinstance(file_path, str) and os.path.splitext(file_path)[1].lower() == ".py":
        return file_path

    return None


def _sort_by_dependencies(modules: list[types.ModuleType], sources: Mapping[str, _ModuleSource]) -> tuple[list[types.ModuleType], dict[str, list[str]]]:
    """Order modules so that imported modules reload before the modules importing them.

    Also returns, for each module, the modules of the batch that it imports.
    """

    import_order = {name: index for index, name in enumerate(sys.modules)}
    by_name = {module.__name__: module for module in modules}
    names = sorted(by_name, key=lambda name: import_order.get(name, -1), reverse=True)
    dependencies: dict[str, list[str]] = {}
    for name in names:
        source = sources.get(name)
        imported_names = source.imports if source is not None else _imported_names(by_name[name])
        dependencies[name] = [other for other in names if other != name and other in imported_names]

    ordered: list[types.ModuleType] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return

        visited.add(name)
        for dependency in dependencies[name]:
            visit(dependency)
        ordered.append(by_name[name])

    for name in names:
        visit(name)

    return ordered, dependencies


def _imported_names(module: types.ModuleType, tree: ast.Module | None = None) -> set[str]:
    """Collect the absolute names of the modules, and of the names in them, that a module's source file imports.

    ``tree`` is the parsed source, when the caller has it.
    """

    if tree is None:
        file_path = module.__dict__.get("__file__")
        if not isinstance(file_path, str) or not os.path.isfile(file_path):
            return set()

        try:
            with tokenize.open(file_path) as source_file:
                tree = ast.parse(source_file.read(), filename=file_path)
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            # The reload reports the error; the order does not matter for a module that fails.
            return set()

    package = module.__dict__.get("__package__") or ""
    names: set[str] = set()
    for node in _import_statements(tree.body):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _add_name_and_parents(names, alias.name)
        else:
            base = _resolve_import_base(node, package)
            if base is None:
                continue

            _add_name_and_parents(names, base)
            for alias in node.names:
                names.add(f"{base}.{alias.name}")

    return names


def _import_statements(body: list[ast.stmt]) -> Iterator[ast.Import | ast.ImportFrom]:
    """The import statements of a module, also those in its functions, classes, and blocks.

    Only statements are visited: most of a syntax tree is expressions, and those hold no statements.
    """

    pending: list[list[Any]] = [body]
    while pending:
        for node in pending.pop():
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                yield node
                continue

            for name in _BLOCK_FIELDS:
                block = getattr(node, name, None)
                if block:
                    pending.append(block)


# The fields of a statement, exception handler, or match case that hold statements
_BLOCK_FIELDS = ("body", "orelse", "finalbody", "handlers", "cases")


def _resolve_import_base(node: ast.ImportFrom, package: str) -> str | None:
    if node.level == 0:
        return node.module

    package_parts = package.split(".") if package else []
    if node.level - 1 > len(package_parts):
        return None

    base_parts = package_parts[: len(package_parts) - (node.level - 1)]
    if node.module:
        base_parts.append(node.module)

    return ".".join(base_parts) or None


def _add_name_and_parents(names: set[str], dotted_name: str) -> None:
    parts = dotted_name.split(".")
    for index in range(1, len(parts) + 1):
        names.add(".".join(parts[:index]))


def _log_report(report: ReloadReport) -> None:
    if report.reloaded:
        ue.Log(
            f"{_LOG_PREFIX} Reloaded {len(report.reloaded)} module(s): {', '.join(report.reloaded)} "
            f"({report.functions} functions and {report.classes} classes updated in place; "
            f"{report.kept} globals kept; {report.references} references redirected)"
        )

    for name, reasons in report.rejected.items():
        ue.LogError(
            f"{_LOG_PREFIX} {name} was not reloaded because these changes cannot keep the identity of existing "
            f"definitions: {reasons}. The previous version keeps running; restart to apply the changes."
        )

    for name, error in report.failed.items():
        ue.LogError(f"{_LOG_PREFIX} Failed to reload {name}; the previous version stays active.\n{error}")
