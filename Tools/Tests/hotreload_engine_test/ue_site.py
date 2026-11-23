"""Engine test of the hot reload: run it with Tools/Tests/run_hotreload_engine_test.py.

This is the ue_site module of a script directory of its own. It writes scripts next to itself, edits them the way
an editor saves files, and checks what the file watcher, the reloader, and the generated Unreal types do. The
results go to result.txt next to the script directory, ending with a line "DONE failures=<count>".
"""

import importlib
import os
import time
import traceback
import types
from typing import Any, Callable, Iterator

import ue

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
RESULT_PATH = os.path.join(os.path.dirname(SCRIPT_DIR), "result.txt")
LOG_PATH = os.path.join(SCRIPT_DIR, "hr_test_log.py")
PLAIN_PATH = os.path.join(SCRIPT_DIR, "hr_test_plain.py")
UNREAL_PATH = os.path.join(SCRIPT_DIR, "hr_test_unreal.py")

PLAIN = (
    "import hr_test_log\n"
    "hr_test_log.executions.append('plain')\n"
    "SPEED = %(speed)d\n"
    "TABLE = %(table)s\n"
    "_state = {}\n"
    "\n"
    "def version():\n"
    "    return %(version)d\n"
)

UNREAL = (
    "import ue\n"
    "\n"
    "calls = []\n"
    "\n"
    "def version():\n"
    "    return %(version)d\n"
    "\n"
    "@ue.uclass()\n"
    "class HRTestParent(ue.Object):\n"
    "    def _post_init(self):\n"
    "%(post_init)s"
    "        calls.append('parent v%(version)d on ' + type(self).__name__)\n"
    "\n"
    "%(functions)s"
    "\n"
    "@ue.uclass()\n"
    "class HRTestChild(HRTestParent):\n"
    "    @ue.ufunction(Ret=str)\n"
    "    def Describe(self):\n"
    "        return %(describe)s\n"
)
ALPHA = "    @ue.ufunction(Ret=int)\n    def Alpha(self):\n        return %d\n\n"
BETA = "    @ue.ufunction(Ret=int)\n    def Beta(self):\n        return %d\n\n"
GAMMA = "    @ue.ufunction(Ret=int)\n    def Gamma(self):\n        return 3\n\n"
# A _post_init that starts calling super() uses other closure variables than before.
CALL_SUPER = "        super()._post_init()\n"

# Seconds to give the watcher before a reload counts as missing, and to wait when no reload is expected.
RELOAD_TIMEOUT = 15.0
QUIET_TIME = 2.0

_start = 0.0
_scenario: Iterator[Callable[[], bool]] | None = None
_wait: Callable[[], bool] | None = None
_failures = 0


def _write(message: str) -> None:
    with open(RESULT_PATH, "a", encoding="utf-8") as handle:
        handle.write(message + "\n")
    ue.Log("[hot reload test] " + message)


def _check(label: str, actual: Any, expected: Any) -> None:
    global _failures

    if actual == expected:
        _write("ok    %s: %r" % (label, actual))
    else:
        _failures += 1
        _write("FAIL  %s: %r, expected %r" % (label, actual, expected))


def _save(path: str, source: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(source)


def _until(condition: Callable[[], bool], seconds: float) -> tuple[Callable[[], bool], list[bool]]:
    """Wait until the watcher made the condition true, or for the given time; the list tells which."""

    deadline = time.monotonic() + seconds
    reached = [False]

    def done() -> bool:
        reached[0] = bool(condition())
        return reached[0] or time.monotonic() > deadline

    return done, reached


def on_init() -> None:
    global _start

    with open(RESULT_PATH, "w", encoding="utf-8") as handle:
        handle.write("START\n")
    _save(LOG_PATH, "executions = []\n")
    _save(PLAIN_PATH, PLAIN % {"speed": 600, "table": "{'a': 1}", "version": 1})
    _save(UNREAL_PATH, UNREAL % {"version": 1, "post_init": "", "functions": ALPHA % 1 + BETA % 2, "describe": "'child'"})
    _start = time.monotonic()


def _run() -> Iterator[Callable[[], bool]]:
    import ue_hotreload

    log: types.ModuleType = importlib.import_module("hr_test_log")
    plain: types.ModuleType = importlib.import_module("hr_test_plain")
    unreal: types.ModuleType = importlib.import_module("hr_test_unreal")
    tracked = sorted(name for name in ("hr_test_plain", "hr_test_unreal") if name in ue_hotreload._source_records)
    _check("sources of the loaded scripts are tracked", tracked, ["hr_test_plain", "hr_test_unreal"])

    # Edited data and code, picked up by the watcher.
    plain._state["key"] = "kept"
    _save(PLAIN_PATH, PLAIN % {"speed": 900, "table": "{'a': 1, 'b': 2}", "version": 2})
    done, reached = _until(lambda: plain.version() == 2, RELOAD_TIMEOUT)
    yield done
    _check("watcher reloaded the plain module", reached[0], True)
    _check("edited data took the file's values", (plain.SPEED, plain.TABLE), (900, {"a": 1, "b": 2}))
    _check("unchanged data kept its state", plain._state, {"key": "kept"})
    _check("module body executions", len(log.executions), 2)

    # A save without changes is not executed again.
    _save(PLAIN_PATH, PLAIN % {"speed": 900, "table": "{'a': 1, 'b': 2}", "version": 2})
    done, reached = _until(lambda: False, QUIET_TIME)
    yield done
    _check("module body executions after saving without changes", len(log.executions), 2)

    # A syntax error keeps the previous version; fixing it reloads.
    broken = (PLAIN % {"speed": 900, "table": "{'a': 1, 'b': 2}", "version": 3}).replace("def version():", "def version(:")
    _save(PLAIN_PATH, broken)
    done, reached = _until(lambda: False, QUIET_TIME)
    yield done
    _check("version after a syntax error", plain.version(), 2)
    _save(PLAIN_PATH, PLAIN % {"speed": 900, "table": "{'a': 1, 'b': 2}", "version": 3})
    done, reached = _until(lambda: plain.version() == 3, RELOAD_TIMEOUT)
    yield done
    _check("fixed file reloaded", reached[0], True)

    # Unreal types: reordered UFunctions, functions that start using their class or super(), an inherited
    # _post_init, and an object that only Python holds, which a garbage collection forced by the reload would destroy.
    parent_type: type = unreal.HRTestParent
    child_type: type = unreal.HRTestChild
    probe: ue.Object = ue.NewObject(child_type)
    _check("inherited _post_init ran for the child", unreal.calls[-1], "parent v1 on HRTestChild")
    _save(UNREAL_PATH, UNREAL % {"version": 2, "post_init": CALL_SUPER, "functions": BETA % 2 + ALPHA % 10, "describe": "__class__.__name__ + '!'"})
    done, reached = _until(lambda: unreal.version() == 2, RELOAD_TIMEOUT)
    yield done
    _check("watcher reloaded the module with Unreal types", reached[0], True)
    _check("Unreal types kept", (unreal.HRTestParent is parent_type, unreal.HRTestChild is child_type), (True, True))
    _check("object held only by Python survived the reload", probe.IsValid(), True)
    _check("functions of the existing object run new code", (probe.Alpha(), probe.Beta(), probe.Describe()), (10, 2, "HRTestChild!"))
    child: ue.Object = ue.NewObject(child_type)
    _check("inherited _post_init runs the reloaded code", unreal.calls[-1], "parent v2 on HRTestChild")
    _check("functions of a new object", (child.Alpha(), child.Beta(), child.Describe()), (10, 2, "HRTestChild!"))

    # A changed definition is rejected, and reverting it reloads again.
    _save(UNREAL_PATH, UNREAL % {"version": 3, "post_init": CALL_SUPER, "functions": BETA % 2 + ALPHA % 10 + GAMMA, "describe": "__class__.__name__ + '!'"})
    done, reached = _until(lambda: False, QUIET_TIME)
    yield done
    _check("version after adding a UFunction", unreal.version(), 2)
    report = ue_hotreload.reload_modules(["hr_test_unreal"])
    _check("adding a UFunction is rejected", sorted(report.rejected), ["hr_test_unreal"])
    _save(UNREAL_PATH, UNREAL % {"version": 4, "post_init": CALL_SUPER, "functions": BETA % 2 + ALPHA % 11, "describe": "__class__.__name__ + '?'"})
    done, reached = _until(lambda: unreal.version() == 4, RELOAD_TIMEOUT)
    yield done
    _check("reverted definition reloaded", reached[0], True)
    _check("functions after the second reload", (probe.Alpha(), probe.Describe()), (11, "HRTestChild?"))
    ue.NewObject(child_type)
    _check("inherited _post_init after the second reload", unreal.calls[-1], "parent v4 on HRTestChild")
    _check("object held only by Python is still valid", probe.IsValid(), True)

    # The console command finds changes without the watcher.
    _save(PLAIN_PATH, PLAIN % {"speed": 901, "table": "{'a': 1, 'b': 2}", "version": 4})
    ue.KismetSystemLibrary.ExecuteConsoleCommand(None, "UnrealPython.Reload")
    _check("UnrealPython.Reload without arguments reloaded the changed file", (plain.version(), plain.SPEED), (4, 901))


def _finish(message: str) -> None:
    global _scenario, _wait

    _write(message)
    _scenario = iter(())
    _wait = lambda: False
    ue.KismetSystemLibrary.ExecuteConsoleCommand(None, "quit")


def on_tick() -> None:
    global _scenario, _wait

    if _scenario is None:
        # Give the engine a moment to finish starting.
        if time.monotonic() - _start < 3.0:
            return
        _scenario = _run()

    if _wait is not None and not _wait():
        return

    try:
        _wait = next(_scenario)
    except StopIteration:
        _finish("DONE failures=%d" % _failures)
    except Exception:
        _finish("FAIL the test raised\n%s\nDONE failures=%d" % (traceback.format_exc(), _failures + 1))


def on_shutdown() -> None:
    pass
