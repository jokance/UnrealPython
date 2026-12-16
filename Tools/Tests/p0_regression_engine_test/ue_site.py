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


TESTS: list[tuple[str, Callable[[], None]]] = [
    ("BUG-02_tupyptr_reentrant_dealloc", test_bug02_tupyptr_reentrant_dealloc),
]


def on_init() -> None:
    global _RAN
    _RAN = False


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
    ue.Log("[P0Test] on_shutdown complete")
