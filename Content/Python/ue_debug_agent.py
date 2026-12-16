"""In-process Python 3.14 runtime debug agent for UnrealPythonDebug / UnrealPythonMCP.

Runs on the Unreal GameThread (under FUPyScopedGIL) and handles JSON-RPC payloads
dispatched from C++ (`UPyDebugPythonTools`).

Capabilities:
- Phase 1: Structured exception hook & ring buffer, safe eval/exec with stdout/stderr
  capture & soft timeout guard, structured `ue_hotreload` wrapper.
- Phase 2: Bounded object/module inspector, weak handle table, VM memory/GC telemetry.
- Phase 3: Non-blocking `sys.monitoring` function tracing, conditional soft breakpoints
  with call-stack/locals snapshots + pause requests, and frame/function profiler.
"""

from __future__ import annotations

import builtins
import collections
import cProfile
import gc
import importlib
import inspect
import io
import json
import os
import pstats
import sys
import time
import traceback
import types
import weakref
from typing import Any, Callable

_HAS_SYS_MONITORING: bool = sys.version_info >= (3, 12) and hasattr(sys, "monitoring")
_TOOL_ID_INSIGHTS: int = 2
_TOOL_ID_TRACE: int = 3
_TOOL_ID_BREAKPOINT: int = 4
_TOOL_ID_TIMEOUT: int = 5

_MAX_EXCEPTIONS: int = 200
_MAX_TRACE_EVENTS: int = 500
_MAX_BP_HITS: int = 200
_MAX_WATCH_EVENTS: int = 300
_MAX_HANDLES: int = 512

# Populated at runtime by C++ UPyDebugPythonTools::BindInsightsCallbacks when running inside UE.
_cpp_insights_begin: Callable[..., None] | None = None
_cpp_insights_end: Callable[[], None] | None = None


def _safe_repr(value: Any, max_len: int = 300) -> str:
    try:
        text = repr(value)
    except Exception as exc:  # noqa: BLE001 - arbitrary user objects may fail __repr__
        text = f"<unreprable {type(value).__name__}: {exc}>"
    if max_len > 0 and len(text) > max_len:
        return text[:max_len] + "...[truncated]"
    return text


def _truncate_str(text: str, max_len: int) -> str:
    if max_len > 0 and len(text) > max_len:
        return text[:max_len] + "...[truncated]"
    return text


class _TeeStream:
    """Writes to an in-memory StringIO buffer and optionally echoes to the original stream."""

    def __init__(self, target: Any, echo: bool) -> None:
        self._target = target
        self._echo = echo
        self._buffer = io.StringIO()

    def write(self, data: str) -> int:
        written = self._buffer.write(data)
        if self._echo and self._target is not None:
            self._target.write(data)
        return written

    def flush(self) -> None:
        if self._echo and self._target is not None:
            self._target.flush()

    def getvalue(self) -> str:
        return self._buffer.getvalue()


class _HandleRegistry:
    """Bounded handle table mapping `pyh:<n>` to live Python objects without leaking memory."""

    def __init__(self, max_handles: int = _MAX_HANDLES) -> None:
        self._max_handles = max_handles
        self._next_id = 1
        self._entries: collections.OrderedDict[str, tuple[bool, Any]] = collections.OrderedDict()

    def register(self, obj: Any) -> str:
        handle = f"pyh:{self._next_id}"
        self._next_id += 1
        try:
            ref = weakref.ref(obj)
            self._entries[handle] = (True, ref)
        except TypeError:
            self._entries[handle] = (False, obj)

        while len(self._entries) > self._max_handles:
            self._entries.popitem(last=False)
        return handle

    def resolve(self, handle: str) -> tuple[bool, Any]:
        entry = self._entries.get(handle)
        if entry is None:
            return False, None
        is_weak, stored = entry
        if is_weak:
            obj = stored()
            if obj is None:
                self._entries.pop(handle, None)
                return False, None
            self._entries.move_to_end(handle)
            return True, obj
        self._entries.move_to_end(handle)
        return True, stored

    def active_count(self) -> int:
        dead: list[str] = []
        for key, (is_weak, stored) in self._entries.items():
            if is_weak and stored() is None:
                dead.append(key)
        for key in dead:
            self._entries.pop(key, None)
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()


def _format_frame_locals(frame: types.FrameType, max_items: int = 20, max_str_len: int = 200) -> dict[str, str]:
    result: dict[str, str] = {}
    count = 0
    for name, val in frame.f_locals.items():
        if count >= max_items:
            result["__truncated__"] = f"+{len(frame.f_locals) - count} more"
            break
        result[str(name)] = _safe_repr(val, max_str_len)
        count += 1
    return result


def _capture_stack(frame: types.FrameType | None, max_depth: int = 12, max_locals: int = 15) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    curr = frame
    while curr is not None and len(frames) < max_depth:
        code = curr.f_code
        frames.append(
            {
                "file": code.co_filename,
                "line": curr.f_lineno,
                "func": code.co_qualname if hasattr(code, "co_qualname") else code.co_name,
                "locals": _format_frame_locals(curr, max_items=max_locals, max_str_len=200),
            }
        )
        curr = curr.f_back
    return frames


def _extract_tb_frames(tb: types.TracebackType | None, max_depth: int = 16) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    curr = tb
    while curr is not None and len(frames) < max_depth:
        frame = curr.tb_frame
        code = frame.f_code
        frames.append(
            {
                "file": code.co_filename,
                "line": curr.tb_lineno,
                "func": code.co_qualname if hasattr(code, "co_qualname") else code.co_name,
                "locals": _format_frame_locals(frame, max_items=12, max_str_len=160),
            }
        )
        curr = curr.tb_next
    return frames


def _resolve_target_object(
    target: str,
    context: dict[str, Any],
    handles: _HandleRegistry,
) -> tuple[bool, Any, str]:
    if not target:
        return False, None, "Target path must not be empty."

    if target.startswith("pyh:"):
        found, obj = handles.resolve(target)
        if not found:
            return False, None, f"Handle '{target}' was not found or has been garbage collected."
        return True, obj, ""

    if target in ("world", "game_instance", "py_game_instance"):
        if target in context and context[target] is not None:
            return True, context[target], ""
        return False, None, f"Context object '{target}' is not available in the current world."

    parts = target.split(".")
    # Find the longest loaded module prefix in sys.modules.
    matched_mod: Any = None
    split_index = 0
    for idx in range(len(parts), 0, -1):
        candidate = ".".join(parts[:idx])
        if candidate in sys.modules:
            matched_mod = sys.modules[candidate]
            split_index = idx
            break

    if matched_mod is None:
        return False, None, f"Module for target '{target}' is not loaded in sys.modules."

    curr = matched_mod
    for attr in parts[split_index:]:
        if isinstance(curr, dict) and attr in curr:
            curr = curr[attr]
        elif isinstance(curr, (list, tuple)) and attr.isdigit():
            idx_val = int(attr)
            if 0 <= idx_val < len(curr):
                curr = curr[idx_val]
            else:
                return False, None, f"Index {idx_val} out of range while resolving '{target}'."
        elif hasattr(curr, attr):
            curr = getattr(curr, attr)
        else:
            return False, None, f"Attribute '{attr}' not found while resolving '{target}'."

    return True, curr, ""


def _resolve_code_object(obj: Any) -> types.CodeType | None:
    if isinstance(obj, types.CodeType):
        return obj
    if isinstance(obj, types.FunctionType):
        return obj.__code__
    if isinstance(obj, types.MethodType):
        return obj.__func__.__code__
    if isinstance(obj, (staticmethod, classmethod)):
        func = obj.__func__
        if isinstance(func, types.FunctionType):
            return func.__code__
    if isinstance(obj, property) and isinstance(obj.fget, types.FunctionType):
        return obj.fget.__code__
    unwrapped = inspect.unwrap(obj) if callable(obj) else None
    if isinstance(unwrapped, types.FunctionType):
        return unwrapped.__code__
    return None


def _resolve_code_targets(target: str, obj: Any) -> list[tuple[str, types.CodeType]]:
    """Resolve a function, method, class, or module into one or more `(name, CodeType)` pairs."""
    single = _resolve_code_object(obj)
    if single is not None:
        return [(target, single)]

    results: list[tuple[str, types.CodeType]] = []
    seen_codes: set[types.CodeType] = set()

    def _add_cls_methods(cls_prefix: str, cls_obj: type) -> None:
        for attr_name, raw_member in cls_obj.__dict__.items():
            if attr_name.startswith("__") and attr_name.endswith("__") and attr_name not in ("__init__", "__call__"):
                continue
            code = _resolve_code_object(raw_member)
            if code is not None and code not in seen_codes:
                seen_codes.add(code)
                results.append((f"{cls_prefix}.{attr_name}", code))

    if isinstance(obj, type):
        _add_cls_methods(target, obj)
        return results

    if isinstance(obj, types.ModuleType):
        mod_name = obj.__name__
        for attr_name, member in obj.__dict__.items():
            if attr_name.startswith("__") and attr_name.endswith("__"):
                continue
            if isinstance(member, type):
                if getattr(member, "__module__", None) == mod_name:
                    _add_cls_methods(f"{target}.{attr_name}", member)
                continue
            code = _resolve_code_object(member)
            if code is not None and code not in seen_codes:
                member_mod = getattr(member, "__module__", None)
                if member_mod == mod_name:
                    seen_codes.add(code)
                    results.append((f"{target}.{attr_name}", code))
        return results

    return results


class _EvalTimeoutGuard:
    """Interrupts runaway loops in python_eval / python_exec using sys.monitoring (or settrace fallback)."""

    def __init__(self, timeout_ms: float) -> None:
        self._timeout_sec = max(0.05, min(timeout_ms / 1000.0, 10.0))
        self._deadline = 0.0
        self._using_monitoring = False
        self._prev_trace: Any = None
        self._armed = False

    def _disarm(self) -> None:
        if not self._armed:
            return
        self._armed = False
        if self._using_monitoring:
            mon = sys.monitoring
            mon.set_events(_TOOL_ID_TIMEOUT, 0)
            mon.register_callback(_TOOL_ID_TIMEOUT, mon.events.LINE, None)
            if mon.get_tool(_TOOL_ID_TIMEOUT) is not None:
                mon.free_tool_id(_TOOL_ID_TIMEOUT)
            self._using_monitoring = False
        elif self._prev_trace is None and sys.gettrace() == self._trace_fallback:
            sys.settrace(None)

    def _check_deadline(self, *_args: Any) -> Any:
        if self._armed and time.perf_counter() > self._deadline:
            # Disarm BEFORE raising so __exit__ / exception handlers never re-trigger TimeoutError.
            self._disarm()
            raise TimeoutError(f"Execution exceeded soft timeout ({self._timeout_sec * 1000.0:.0f} ms).")
        return None

    def _trace_fallback(self, _frame: types.FrameType, _event: str, _arg: Any) -> Any:
        if self._armed and time.perf_counter() > self._deadline:
            self._disarm()
            raise TimeoutError(f"Execution exceeded soft timeout ({self._timeout_sec * 1000.0:.0f} ms).")
        return self._trace_fallback

    def __enter__(self) -> _EvalTimeoutGuard:
        self._deadline = time.perf_counter() + self._timeout_sec
        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            if mon.get_tool(_TOOL_ID_TIMEOUT) is None:
                mon.use_tool_id(_TOOL_ID_TIMEOUT, "ue_debug_timeout")
                mon.register_callback(_TOOL_ID_TIMEOUT, mon.events.LINE, self._check_deadline)
                mon.set_events(_TOOL_ID_TIMEOUT, mon.events.LINE)
                self._using_monitoring = True
                self._armed = True
                return self
        self._prev_trace = sys.gettrace()
        if self._prev_trace is None:
            sys.settrace(self._trace_fallback)
            self._armed = True
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self._disarm()


class _TraceManager:
    """Phase 3 non-blocking function tracer powered by Python 3.14 sys.monitoring (+ optional Unreal Insights scopes)."""

    def __init__(self) -> None:
        self._targets: dict[str, tuple[types.CodeType, str, bool]] = {}
        self._code_to_target: dict[types.CodeType, tuple[str, bool]] = {}
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=_MAX_TRACE_EVENTS)
        self._call_starts: dict[int, list[tuple[float, bool]]] = {}
        self._seq: int = 0
        self._current_frame: int = 0
        self._monitoring_active: bool = False
        self._fallback_prev_trace: Any = None

    def set_frame_counter(self, frame: int) -> None:
        self._current_frame = frame

    def has_active_traces(self) -> bool:
        return bool(self._targets)

    def _record(self, payload: dict[str, Any]) -> None:
        self._seq += 1
        payload["seq"] = self._seq
        payload["timestamp"] = time.time()
        payload["frame"] = self._current_frame
        self._events.append(payload)

    def _on_py_start(self, code: types.CodeType, _instruction_offset: int) -> Any:
        entry = self._code_to_target.get(code)
        if entry is None:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        target, emit_insights = entry
        insights_opened = False
        if emit_insights and _cpp_insights_begin is not None:
            _cpp_insights_begin(f"Py:{target}", code.co_filename, code.co_firstlineno)
            insights_opened = True
        key = id(code)
        stack = self._call_starts.setdefault(key, [])
        stack.append((time.perf_counter(), insights_opened))

        caller_frame = sys._getframe(1)
        self._record(
            {
                "event": "call",
                "target": target,
                "args": _format_frame_locals(caller_frame, max_items=12, max_str_len=160),
            }
        )
        return None

    def _on_py_return(self, code: types.CodeType, _instruction_offset: int, retval: Any) -> Any:
        entry = self._code_to_target.get(code)
        if entry is None:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        target, _emit_insights = entry
        stack = self._call_starts.get(id(code))
        elapsed_ms = 0.0
        if stack:
            start_ts, insights_opened = stack.pop()
            elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
            if insights_opened and _cpp_insights_end is not None:
                _cpp_insights_end()
        self._record(
            {
                "event": "return",
                "target": target,
                "return_value": _safe_repr(retval, 240),
                "elapsed_ms": round(elapsed_ms, 4),
            }
        )
        return None

    def _on_py_unwind(self, code: types.CodeType, _instruction_offset: int, exception: BaseException) -> Any:
        entry = self._code_to_target.get(code)
        if entry is None:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        target, _emit_insights = entry
        stack = self._call_starts.get(id(code))
        elapsed_ms = 0.0
        if stack:
            start_ts, insights_opened = stack.pop()
            elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
            if insights_opened and _cpp_insights_end is not None:
                _cpp_insights_end()
        self._record(
            {
                "event": "exception",
                "target": target,
                "exception_type": type(exception).__name__,
                "exception_message": _safe_repr(exception, 240),
                "elapsed_ms": round(elapsed_ms, 4),
            }
        )
        return None

    def _fallback_trace(self, frame: types.FrameType, event: str, arg: Any) -> Any:
        code = frame.f_code
        entry = self._code_to_target.get(code)
        if entry is None:
            return None
        target, emit_insights = entry
        if event == "call":
            insights_opened = False
            if emit_insights and _cpp_insights_begin is not None:
                _cpp_insights_begin(f"Py:{target}", code.co_filename, code.co_firstlineno)
                insights_opened = True
            self._call_starts.setdefault(id(code), []).append((time.perf_counter(), insights_opened))
            self._record(
                {
                    "event": "call",
                    "target": target,
                    "args": _format_frame_locals(frame, max_items=12, max_str_len=160),
                }
            )
            return self._fallback_trace
        if event == "return":
            stack = self._call_starts.get(id(code))
            elapsed_ms = 0.0
            if stack:
                start_ts, insights_opened = stack.pop()
                elapsed_ms = (time.perf_counter() - start_ts) * 1000.0
                if insights_opened and _cpp_insights_end is not None:
                    _cpp_insights_end()
            self._record(
                {
                    "event": "return",
                    "target": target,
                    "return_value": _safe_repr(arg, 240),
                    "elapsed_ms": round(elapsed_ms, 4),
                }
            )
            return self._fallback_trace
        if event == "exception":
            exc_type, exc_val, _tb = arg
            self._record(
                {
                    "event": "exception",
                    "target": target,
                    "exception_type": exc_type.__name__ if exc_type else "Exception",
                    "exception_message": _safe_repr(exc_val, 240),
                }
            )
            return self._fallback_trace
        return self._fallback_trace

    def _ensure_monitoring(self) -> None:
        if self._monitoring_active:
            return
        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            if mon.get_tool(_TOOL_ID_TRACE) is None:
                mon.use_tool_id(_TOOL_ID_TRACE, "ue_debug_trace")
            mon.register_callback(_TOOL_ID_TRACE, mon.events.PY_START, self._on_py_start)
            mon.register_callback(_TOOL_ID_TRACE, mon.events.PY_RETURN, self._on_py_return)
            mon.register_callback(_TOOL_ID_TRACE, mon.events.PY_UNWIND, self._on_py_unwind)
            # PY_UNWIND is global-only in PEP 669 (only fires on exception unwind, zero normal-path overhead).
            mon.set_events(_TOOL_ID_TRACE, mon.events.PY_UNWIND)
            self._monitoring_active = True
        else:
            self._fallback_prev_trace = sys.gettrace()
            sys.settrace(self._fallback_trace)
            self._monitoring_active = True

    def _release_monitoring_if_empty(self) -> None:
        if self._targets or not self._monitoring_active:
            return
        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            mon.set_events(_TOOL_ID_TRACE, 0)
            mon.register_callback(_TOOL_ID_TRACE, mon.events.PY_START, None)
            mon.register_callback(_TOOL_ID_TRACE, mon.events.PY_RETURN, None)
            mon.register_callback(_TOOL_ID_TRACE, mon.events.PY_UNWIND, None)
            if mon.get_tool(_TOOL_ID_TRACE) is not None:
                mon.free_tool_id(_TOOL_ID_TRACE)
        else:
            if sys.gettrace() == self._fallback_trace:
                sys.settrace(self._fallback_prev_trace)
        self._monitoring_active = False

    def add(self, target: str, code: types.CodeType, emit_insights: bool = False) -> dict[str, Any]:
        self._ensure_monitoring()
        self._targets[target] = (code, code.co_filename, bool(emit_insights))
        self._code_to_target[code] = (target, bool(emit_insights))
        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            local_events = mon.events.PY_START | mon.events.PY_RETURN
            mon.set_local_events(_TOOL_ID_TRACE, code, local_events)
        return {
            "target": target,
            "file": code.co_filename,
            "first_line": code.co_firstlineno,
            "emit_insights": bool(emit_insights),
            "insights_available": _cpp_insights_begin is not None,
            "backend": "sys.monitoring" if _HAS_SYS_MONITORING else "sys.settrace",
        }

    def remove(self, target: str) -> int:
        prefix = target + "."
        matched = [name for name in list(self._targets.keys()) if name == target or name.startswith(prefix)]
        for name in matched:
            entry = self._targets.pop(name, None)
            if entry is None:
                continue
            code, _filename, _emit_insights = entry
            self._code_to_target.pop(code, None)
            self._call_starts.pop(id(code), None)
            if _HAS_SYS_MONITORING and self._monitoring_active:
                sys.monitoring.set_local_events(_TOOL_ID_TRACE, code, 0)
        if matched:
            self._release_monitoring_if_empty()
        return len(matched)

    def clear_all(self) -> None:
        for target in list(self._targets.keys()):
            self.remove(target)
        self._events.clear()

    def list_targets(self) -> list[dict[str, Any]]:
        return [
            {"target": name, "file": filename, "first_line": code.co_firstlineno, "emit_insights": emit_insights}
            for name, (code, filename, emit_insights) in self._targets.items()
        ]

    def get_events(self, since_seq: int = 0, limit: int = 100) -> dict[str, Any]:
        matched = [evt for evt in self._events if evt["seq"] > since_seq]
        capped = matched[: max(1, min(limit, 500))]
        next_seq = capped[-1]["seq"] if capped else since_seq
        return {
            "events": capped,
            "count": len(capped),
            "next_seq": next_seq,
            "latest_seq": self._seq,
            "truncated": len(matched) > len(capped),
        }


class _SoftBreakpointManager:
    """Phase 3 non-blocking conditional soft breakpoints powered by sys.monitoring."""

    def __init__(self) -> None:
        self._breakpoints: dict[str, dict[str, Any]] = {}
        self._code_to_bps: dict[types.CodeType, list[str]] = {}
        self._hits: collections.deque[dict[str, Any]] = collections.deque(maxlen=_MAX_BP_HITS)
        self._next_bp_id: int = 1
        self._next_hit_seq: int = 0
        self._current_frame: int = 0
        self._pending_pause: bool = False
        self._monitoring_active: bool = False
        self._fallback_prev_trace: Any = None

    def set_frame_counter(self, frame: int) -> None:
        self._current_frame = frame

    def has_active_breakpoints(self) -> bool:
        return any(bp["enabled"] for bp in self._breakpoints.values())

    def consume_pause_request(self) -> bool:
        if self._pending_pause:
            self._pending_pause = False
            return True
        return False

    def _evaluate_hit(self, bp: dict[str, Any], frame: types.FrameType, line_number: int) -> None:
        if not bp["enabled"]:
            return
        expected_line = bp["line"]
        if expected_line is not None and line_number != expected_line:
            return
        condition = bp["condition"]
        if condition:
            try:
                matched = bool(eval(condition, frame.f_globals, frame.f_locals))  # noqa: S307
            except Exception:  # noqa: BLE001
                matched = False
            if not matched:
                return

        bp["hit_count"] += 1
        self._next_hit_seq += 1
        hit_record = {
            "seq": self._next_hit_seq,
            "bp_id": bp["bp_id"],
            "target": bp["target"],
            "timestamp": time.time(),
            "frame": self._current_frame,
            "file": frame.f_code.co_filename,
            "line": line_number,
            "func": frame.f_code.co_qualname if hasattr(frame.f_code, "co_qualname") else frame.f_code.co_name,
            "stack": _capture_stack(frame, max_depth=10, max_locals=15),
        }
        self._hits.append(hit_record)

        if bp["pause_game"]:
            self._pending_pause = True

        if bp["hit_limit"] > 0 and bp["hit_count"] >= bp["hit_limit"]:
            bp["enabled"] = False
            self._refresh_code_events(bp["code"])

    def _on_py_start(self, code: types.CodeType, _instruction_offset: int) -> Any:
        bp_ids = self._code_to_bps.get(code)
        if not bp_ids:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        frame = sys._getframe(1)
        for bp_id in list(bp_ids):
            bp = self._breakpoints.get(bp_id)
            if bp is not None and bp["line"] is None:
                self._evaluate_hit(bp, frame, frame.f_lineno)
        return None

    def _on_line(self, code: types.CodeType, line_number: int) -> Any:
        bp_ids = self._code_to_bps.get(code)
        if not bp_ids:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        frame = sys._getframe(1)
        for bp_id in list(bp_ids):
            bp = self._breakpoints.get(bp_id)
            if bp is not None and bp["line"] is not None:
                self._evaluate_hit(bp, frame, line_number)
        return None

    def _fallback_trace(self, frame: types.FrameType, event: str, _arg: Any) -> Any:
        code = frame.f_code
        bp_ids = self._code_to_bps.get(code)
        if not bp_ids:
            return None
        if event == "call":
            for bp_id in list(bp_ids):
                bp = self._breakpoints.get(bp_id)
                if bp is not None and bp["line"] is None:
                    self._evaluate_hit(bp, frame, frame.f_lineno)
            return self._fallback_trace
        if event == "line":
            for bp_id in list(bp_ids):
                bp = self._breakpoints.get(bp_id)
                if bp is not None and bp["line"] is not None:
                    self._evaluate_hit(bp, frame, frame.f_lineno)
            return self._fallback_trace
        return self._fallback_trace

    def _ensure_monitoring(self) -> None:
        if self._monitoring_active:
            return
        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            if mon.get_tool(_TOOL_ID_BREAKPOINT) is None:
                mon.use_tool_id(_TOOL_ID_BREAKPOINT, "ue_debug_breakpoint")
            mon.register_callback(_TOOL_ID_BREAKPOINT, mon.events.PY_START, self._on_py_start)
            mon.register_callback(_TOOL_ID_BREAKPOINT, mon.events.LINE, self._on_line)
            self._monitoring_active = True
        else:
            self._fallback_prev_trace = sys.gettrace()
            sys.settrace(self._fallback_trace)
            self._monitoring_active = True

    def _refresh_code_events(self, code: types.CodeType) -> None:
        if not _HAS_SYS_MONITORING or not self._monitoring_active:
            return
        mon = sys.monitoring
        events = 0
        for bp_id in self._code_to_bps.get(code, ()):
            bp = self._breakpoints.get(bp_id)
            if bp is None or not bp["enabled"]:
                continue
            if bp["line"] is None:
                events |= mon.events.PY_START
            else:
                events |= mon.events.LINE
        mon.set_local_events(_TOOL_ID_BREAKPOINT, code, events)

    def _release_if_empty(self) -> None:
        if self._breakpoints or not self._monitoring_active:
            return
        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            mon.set_events(_TOOL_ID_BREAKPOINT, 0)
            mon.register_callback(_TOOL_ID_BREAKPOINT, mon.events.PY_START, None)
            mon.register_callback(_TOOL_ID_BREAKPOINT, mon.events.LINE, None)
            if mon.get_tool(_TOOL_ID_BREAKPOINT) is not None:
                mon.free_tool_id(_TOOL_ID_BREAKPOINT)
        else:
            if sys.gettrace() == self._fallback_trace:
                sys.settrace(self._fallback_prev_trace)
        self._monitoring_active = False

    def add(
        self,
        target: str,
        code: types.CodeType,
        line: int | None = None,
        condition: str = "",
        pause_game: bool = True,
        hit_limit: int = 1,
    ) -> dict[str, Any]:
        self._ensure_monitoring()
        bp_id = f"bp:{self._next_bp_id}"
        self._next_bp_id += 1
        record: dict[str, Any] = {
            "bp_id": bp_id,
            "target": target,
            "code": code,
            "file": code.co_filename,
            "line": line,
            "condition": condition,
            "pause_game": bool(pause_game),
            "hit_limit": max(0, int(hit_limit)),
            "hit_count": 0,
            "enabled": True,
        }
        self._breakpoints[bp_id] = record
        self._code_to_bps.setdefault(code, []).append(bp_id)
        self._refresh_code_events(code)
        return self._public_bp(record)

    @staticmethod
    def _public_bp(bp: dict[str, Any]) -> dict[str, Any]:
        return {
            "bp_id": bp["bp_id"],
            "target": bp["target"],
            "file": bp["file"],
            "line": bp["line"],
            "condition": bp["condition"],
            "pause_game": bp["pause_game"],
            "hit_limit": bp["hit_limit"],
            "hit_count": bp["hit_count"],
            "enabled": bp["enabled"],
        }

    def remove(self, bp_id: str) -> bool:
        bp = self._breakpoints.pop(bp_id, None)
        if bp is None:
            return False
        code = bp["code"]
        bp_list = self._code_to_bps.get(code)
        if bp_list is not None:
            if bp_id in bp_list:
                bp_list.remove(bp_id)
            if not bp_list:
                self._code_to_bps.pop(code, None)
        self._refresh_code_events(code)
        self._release_if_empty()
        return True

    def clear_all(self) -> None:
        for bp_id in list(self._breakpoints.keys()):
            self.remove(bp_id)
        self._hits.clear()
        self._pending_pause = False

    def list_bps(self) -> list[dict[str, Any]]:
        return [self._public_bp(bp) for bp in self._breakpoints.values()]

    def get_hits(self, since_seq: int = 0, limit: int = 50) -> dict[str, Any]:
        matched = [hit for hit in self._hits if hit["seq"] > since_seq]
        capped = matched[: max(1, min(limit, 200))]
        next_seq = capped[-1]["seq"] if capped else since_seq
        return {
            "hits": capped,
            "count": len(capped),
            "next_seq": next_seq,
            "latest_seq": self._next_hit_seq,
            "truncated": len(matched) > len(capped),
        }


class _ProfilerManager:
    """Phase 3 runtime function hotspot & per-frame spike profiler."""

    def __init__(self) -> None:
        self._active: bool = False
        self._profiler: cProfile.Profile | None = None
        self._start_time: float = 0.0
        self._end_time: float = 0.0
        self._max_duration_sec: float = 0.0
        self._max_frames: int = 0
        self._frames_captured: int = 0
        self._gc_start: tuple[int, int, int] = (0, 0, 0)
        self._gc_end: tuple[int, int, int] = (0, 0, 0)
        self._frame_samples: list[tuple[float, int]] = []
        self._last_report: dict[str, Any] | None = None

    def is_active(self) -> bool:
        return self._active

    def start(self, duration_sec: float = 5.0, max_frames: int = 0) -> dict[str, Any]:
        if self._active:
            self.stop()
        self._profiler = cProfile.Profile()
        self._start_time = time.perf_counter()
        self._end_time = 0.0
        self._max_duration_sec = max(0.0, min(float(duration_sec), 60.0))
        self._max_frames = max(0, int(max_frames))
        self._frames_captured = 0
        self._gc_start = gc.get_count()
        self._gc_end = self._gc_start
        self._frame_samples = []
        self._last_report = None
        self._active = True
        self._profiler.enable()
        return self.status()

    def on_frame_tick(self, delta_sec: float, frame_counter: int) -> bool:
        if not self._active:
            return False
        self._frames_captured += 1
        self._frame_samples.append((delta_sec * 1000.0, frame_counter))
        elapsed = time.perf_counter() - self._start_time
        if self._max_frames > 0 and self._frames_captured >= self._max_frames:
            self.stop()
            return False
        if self._max_duration_sec > 0.0 and elapsed >= self._max_duration_sec:
            self.stop()
            return False
        return True

    def stop(self, top_n: int = 30, sort_by: str = "cumtime") -> dict[str, Any]:
        if self._active and self._profiler is not None:
            self._profiler.disable()
            self._end_time = time.perf_counter()
            self._gc_end = gc.get_count()
            self._active = False
            self._last_report = self._build_report(top_n=top_n, sort_by=sort_by)
        return self.get_report(top_n=top_n, sort_by=sort_by)

    def _build_report(self, top_n: int = 30, sort_by: str = "cumtime") -> dict[str, Any]:
        duration = max(0.0, (self._end_time or time.perf_counter()) - self._start_time)
        hotspots: list[dict[str, Any]] = []
        if self._profiler is not None:
            stats = pstats.Stats(self._profiler)
            items = list(stats.stats.items())
            if sort_by == "tottime":
                items.sort(key=lambda pair: pair[1][2], reverse=True)
            elif sort_by == "ncalls":
                items.sort(key=lambda pair: pair[1][1], reverse=True)
            else:
                items.sort(key=lambda pair: pair[1][3], reverse=True)

            for (filename, lineno, func_name), (cc, nc, tt, ct, _callers) in items[: max(1, min(top_n, 100))]:
                hotspots.append(
                    {
                        "file": filename,
                        "line": lineno,
                        "func": func_name,
                        "primitive_calls": cc,
                        "total_calls": nc,
                        "tottime_ms": round(tt * 1000.0, 4),
                        "cumtime_ms": round(ct * 1000.0, 4),
                        "percall_ms": round((ct * 1000.0 / nc) if nc else 0.0, 4),
                    }
                )

        sorted_frames = sorted(self._frame_samples, key=lambda pair: pair[0], reverse=True)
        peak_frames = [{"frame": f, "delta_ms": round(ms, 3)} for ms, f in sorted_frames[:10]]
        avg_frame_ms = (
            round(sum(ms for ms, _f in self._frame_samples) / len(self._frame_samples), 3)
            if self._frame_samples
            else 0.0
        )

        return {
            "active": self._active,
            "duration_sec": round(duration, 4),
            "frames_captured": self._frames_captured,
            "avg_frame_ms": avg_frame_ms,
            "peak_frames": peak_frames,
            "gc_start": list(self._gc_start),
            "gc_end": list(self._gc_end),
            "gc_delta": [self._gc_end[i] - self._gc_start[i] for i in range(3)],
            "sort_by": sort_by,
            "hotspots": hotspots,
        }

    def status(self) -> dict[str, Any]:
        elapsed = (time.perf_counter() - self._start_time) if self._active else (
            (self._end_time - self._start_time) if self._end_time else 0.0
        )
        return {
            "active": self._active,
            "elapsed_sec": round(max(0.0, elapsed), 4),
            "frames_captured": self._frames_captured,
            "max_duration_sec": self._max_duration_sec,
            "max_frames": self._max_frames,
            "has_report": self._last_report is not None,
        }

    def get_report(self, top_n: int = 30, sort_by: str = "cumtime") -> dict[str, Any]:
        if self._active:
            return self._build_report(top_n=top_n, sort_by=sort_by)
        if self._last_report is not None:
            return self._last_report
        return {"active": False, "has_report": False, "hotspots": []}


class _AttrWatchManager:
    """Watches mutations to object attributes or module globals and records old/new values + caller stacks."""

    def __init__(self) -> None:
        self._watches: dict[str, dict[str, Any]] = {}
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=_MAX_WATCH_EVENTS)
        self._next_watch_id: int = 1
        self._next_seq: int = 0
        self._current_frame: int = 0
        self._hooked_classes: dict[type, Callable[..., Any]] = {}
        self._watched_modules: dict[int, tuple[types.ModuleType, type]] = {}

    def set_frame_counter(self, frame: int) -> None:
        self._current_frame = frame

    def _record(self, watch: dict[str, Any], old_val: Any, new_val: Any, caller_frame: types.FrameType | None) -> None:
        self._next_seq += 1
        watch["hit_count"] += 1
        self._events.append(
            {
                "seq": self._next_seq,
                "watch_id": watch["watch_id"],
                "target": watch["target"],
                "attr": watch["attr"],
                "timestamp": time.time(),
                "frame": self._current_frame,
                "old_value": _safe_repr(old_val, 240),
                "new_value": _safe_repr(new_val, 240),
                "stack": _capture_stack(caller_frame, max_depth=8, max_locals=8),
            }
        )

    def _matching_watches(self, obj: Any, attr: str) -> list[dict[str, Any]]:
        obj_id = id(obj)
        matched: list[dict[str, Any]] = []
        for watch in self._watches.values():
            if watch["obj_id"] == obj_id and (watch["attr"] == "*" or watch["attr"] == attr):
                matched.append(watch)
        return matched

    def _ensure_class_hook(self, cls: type) -> None:
        if cls in self._hooked_classes:
            return
        orig_setattr = cls.__setattr__
        self._hooked_classes[cls] = orig_setattr
        manager = self

        def _hooked_setattr(instance: Any, name: str, value: Any) -> None:
            matched = manager._matching_watches(instance, name)
            old_val = getattr(instance, name, "<unset>") if matched else None
            orig_setattr(instance, name, value)
            if matched:
                caller = sys._getframe(1)
                for w in matched:
                    manager._record(w, old_val, value, caller)

        setattr(cls, "__setattr__", _hooked_setattr)

    def _ensure_module_hook(self, mod: types.ModuleType) -> None:
        mod_id = id(mod)
        if mod_id in self._watched_modules:
            return
        orig_cls = mod.__class__
        manager = self

        class _WatchedModule(orig_cls):  # type: ignore[misc, valid-type]
            def __setattr__(self, name: str, value: Any) -> None:
                matched = manager._matching_watches(self, name)
                old_val = self.__dict__.get(name, "<unset>") if matched else None
                orig_cls.__setattr__(self, name, value)
                if matched:
                    caller = sys._getframe(1)
                    for w in matched:
                        manager._record(w, old_val, value, caller)

        self._watched_modules[mod_id] = (mod, orig_cls)
        mod.__class__ = _WatchedModule

    def add(self, target: str, obj: Any, attr: str) -> tuple[bool, dict[str, Any] | str]:
        if not attr:
            return False, "Parameter 'attr' must not be empty (use attribute name or '*')."

        if isinstance(obj, types.ModuleType):
            self._ensure_module_hook(obj)
            kind = "module"
            hooked_cls: type | None = None
        else:
            cls = type(obj)
            try:
                self._ensure_class_hook(cls)
            except TypeError as exc:
                return False, f"Cannot watch immutable/built-in type '{cls.__name__}': {exc}"
            kind = "instance"
            hooked_cls = cls

        watch_id = f"w:{self._next_watch_id}"
        self._next_watch_id += 1
        try:
            obj_ref: Any = weakref.ref(obj)
            is_weak = True
        except TypeError:
            obj_ref = obj
            is_weak = False

        record: dict[str, Any] = {
            "watch_id": watch_id,
            "target": target,
            "attr": attr,
            "kind": kind,
            "obj_id": id(obj),
            "obj_ref": obj_ref,
            "is_weak": is_weak,
            "hooked_cls": hooked_cls,
            "hit_count": 0,
        }
        self._watches[watch_id] = record
        return True, self._public(record)

    @staticmethod
    def _public(w: dict[str, Any]) -> dict[str, Any]:
        return {
            "watch_id": w["watch_id"],
            "target": w["target"],
            "attr": w["attr"],
            "kind": w["kind"],
            "hit_count": w["hit_count"],
        }

    def remove(self, watch_id: str) -> bool:
        w = self._watches.pop(watch_id, None)
        if w is None:
            return False
        if w["kind"] == "instance" and w["hooked_cls"] is not None:
            cls = w["hooked_cls"]
            if not any(other["hooked_cls"] is cls for other in self._watches.values()):
                orig = self._hooked_classes.pop(cls, None)
                if orig is not None:
                    setattr(cls, "__setattr__", orig)
        elif w["kind"] == "module":
            mod_id = w["obj_id"]
            if not any(other["obj_id"] == mod_id for other in self._watches.values()):
                entry = self._watched_modules.pop(mod_id, None)
                if entry is not None:
                    mod, orig_cls = entry
                    mod.__class__ = orig_cls
        return True

    def clear_all(self) -> None:
        for wid in list(self._watches.keys()):
            self.remove(wid)
        self._events.clear()

    def list_watches(self) -> list[dict[str, Any]]:
        return [self._public(w) for w in self._watches.values()]

    def get_events(self, since_seq: int = 0, limit: int = 100) -> dict[str, Any]:
        matched = [evt for evt in self._events if evt["seq"] > since_seq]
        capped = matched[: max(1, min(limit, 300))]
        next_seq = capped[-1]["seq"] if capped else since_seq
        return {
            "events": capped,
            "count": len(capped),
            "next_seq": next_seq,
            "latest_seq": self._next_seq,
            "truncated": len(matched) > len(capped),
        }


class _GlobalInsightsManager:
    """Short-window global project-script Unreal Insights CPU trace capture powered by sys.monitoring."""

    def __init__(self) -> None:
        self._active: bool = False
        self._start_time: float = 0.0
        self._end_time: float = 0.0
        self._max_duration_sec: float = 5.0
        self._include_stdlib: bool = False
        self._include_prefixes: list[str] = []
        self._exclude_prefixes: list[str] = []
        self._code_label_cache: dict[types.CodeType, str | None] = {}
        self._open_stack: list[int] = []
        self._scopes_emitted: int = 0
        self._unique_labels: set[str] = set()
        self._agent_file_lower: str = str(__file__).lower()
        self._fallback_prev_trace: Any = None

    def is_active(self) -> bool:
        return self._active

    def _classify_code(self, code: types.CodeType) -> str | None:
        if code in self._code_label_cache:
            return self._code_label_cache[code]

        filename = code.co_filename or ""
        fname_lower = filename.lower()
        if (
            not filename
            or filename.startswith("<")
            or fname_lower == self._agent_file_lower
            or fname_lower.endswith("ue_hotreload.py")
        ):
            self._code_label_cache[code] = None
            return None

        if not self._include_stdlib:
            # Bundled python314.zip stdlib modules carry relative co_filename (e.g. "json\\encoder.py").
            if not os.path.isabs(filename) or "python314.zip" in fname_lower or "\\lib\\" in fname_lower or "/lib/python" in fname_lower:
                self._code_label_cache[code] = None
                return None

        # Derive clean dotted module/qualname label from file stem + co_qualname.
        stem = filename.replace("\\", "/").rsplit("/", 1)[-1]
        if stem.endswith(".py"):
            stem = stem[:-3]
        qual = code.co_qualname if hasattr(code, "co_qualname") else code.co_name
        if qual == "<module>":
            self._code_label_cache[code] = None
            return None
        short_name = f"{stem}.{qual}"

        if self._include_prefixes:
            if not any(short_name.startswith(p) or fname_lower.find(p.lower()) >= 0 for p in self._include_prefixes):
                self._code_label_cache[code] = None
                return None
        if self._exclude_prefixes:
            if any(short_name.startswith(p) or fname_lower.find(p.lower()) >= 0 for p in self._exclude_prefixes):
                self._code_label_cache[code] = None
                return None

        label = f"Py:{short_name}"
        self._code_label_cache[code] = label
        return label

    def _on_py_start(self, code: types.CodeType, _offset: int) -> Any:
        if not self._active:
            return None
        label = self._classify_code(code)
        if label is None:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        if _cpp_insights_begin is not None:
            _cpp_insights_begin(label, code.co_filename, code.co_firstlineno)
        self._open_stack.append(id(code))
        self._scopes_emitted += 1
        self._unique_labels.add(label)
        return None

    def _on_py_return(self, code: types.CodeType, _offset: int, _retval: Any) -> Any:
        if not self._active:
            return None
        label = self._classify_code(code)
        if label is None:
            return sys.monitoring.DISABLE if _HAS_SYS_MONITORING else None
        code_id = id(code)
        if self._open_stack and self._open_stack[-1] == code_id:
            self._open_stack.pop()
            if _cpp_insights_end is not None:
                _cpp_insights_end()
        return None

    def _on_py_unwind(self, code: types.CodeType, _offset: int, _exc: BaseException) -> Any:
        if not self._active:
            return None
        code_id = id(code)
        if self._open_stack and self._open_stack[-1] == code_id:
            self._open_stack.pop()
            if _cpp_insights_end is not None:
                _cpp_insights_end()
        return None

    def _fallback_trace(self, frame: types.FrameType, event: str, _arg: Any) -> Any:
        if not self._active:
            return None
        code = frame.f_code
        label = self._classify_code(code)
        if label is None:
            return None
        if event == "call":
            if _cpp_insights_begin is not None:
                _cpp_insights_begin(label, code.co_filename, code.co_firstlineno)
            self._open_stack.append(id(code))
            self._scopes_emitted += 1
            self._unique_labels.add(label)
            return self._fallback_trace
        if event == "return":
            if self._open_stack and self._open_stack[-1] == id(code):
                self._open_stack.pop()
                if _cpp_insights_end is not None:
                    _cpp_insights_end()
            return self._fallback_trace
        return self._fallback_trace

    def start(
        self,
        duration_sec: float = 5.0,
        include_prefixes: list[str] | None = None,
        exclude_prefixes: list[str] | None = None,
        include_stdlib: bool = False,
    ) -> dict[str, Any]:
        if self._active:
            self.stop()

        self._max_duration_sec = max(0.0, min(float(duration_sec), 30.0))
        self._include_stdlib = bool(include_stdlib)
        self._include_prefixes = [str(p) for p in (include_prefixes or []) if str(p).strip()]
        self._exclude_prefixes = [str(p) for p in (exclude_prefixes or []) if str(p).strip()]
        self._code_label_cache.clear()
        self._open_stack.clear()
        self._scopes_emitted = 0
        self._unique_labels.clear()
        self._start_time = time.perf_counter()
        self._end_time = 0.0
        self._active = True

        if _HAS_SYS_MONITORING:
            mon = sys.monitoring
            if mon.get_tool(_TOOL_ID_INSIGHTS) is None:
                mon.use_tool_id(_TOOL_ID_INSIGHTS, "ue_debug_insights")
            mon.register_callback(_TOOL_ID_INSIGHTS, mon.events.PY_START, self._on_py_start)
            mon.register_callback(_TOOL_ID_INSIGHTS, mon.events.PY_RETURN, self._on_py_return)
            mon.register_callback(_TOOL_ID_INSIGHTS, mon.events.PY_UNWIND, self._on_py_unwind)
            mon.set_events(_TOOL_ID_INSIGHTS, mon.events.PY_START | mon.events.PY_RETURN | mon.events.PY_UNWIND)
        else:
            self._fallback_prev_trace = sys.gettrace()
            sys.settrace(self._fallback_trace)

        return self.status()

    def on_frame_tick(self) -> bool:
        if not self._active:
            return False
        if self._max_duration_sec > 0.0 and (time.perf_counter() - self._start_time) >= self._max_duration_sec:
            self.stop()
            return False
        return True

    def stop(self) -> dict[str, Any]:
        if self._active:
            self._active = False
            self._end_time = time.perf_counter()
            if _HAS_SYS_MONITORING:
                mon = sys.monitoring
                mon.set_events(_TOOL_ID_INSIGHTS, 0)
                mon.register_callback(_TOOL_ID_INSIGHTS, mon.events.PY_START, None)
                mon.register_callback(_TOOL_ID_INSIGHTS, mon.events.PY_RETURN, None)
                mon.register_callback(_TOOL_ID_INSIGHTS, mon.events.PY_UNWIND, None)
                if mon.get_tool(_TOOL_ID_INSIGHTS) is not None:
                    mon.free_tool_id(_TOOL_ID_INSIGHTS)
            else:
                if sys.gettrace() == self._fallback_trace:
                    sys.settrace(self._fallback_prev_trace)

            # Drain any scopes still open so Unreal Insights never sees unbalanced begin/end pairs.
            while self._open_stack:
                self._open_stack.pop()
                if _cpp_insights_end is not None:
                    _cpp_insights_end()
        return self.status()

    def status(self) -> dict[str, Any]:
        elapsed = (time.perf_counter() - self._start_time) if self._active else (
            (self._end_time - self._start_time) if self._end_time else 0.0
        )
        return {
            "active": self._active,
            "insights_available": _cpp_insights_begin is not None,
            "backend": "sys.monitoring" if _HAS_SYS_MONITORING else "sys.settrace",
            "elapsed_sec": round(max(0.0, elapsed), 4),
            "max_duration_sec": self._max_duration_sec,
            "scopes_emitted": self._scopes_emitted,
            "unique_functions_count": len(self._unique_labels),
            "unique_functions_sample": sorted(self._unique_labels)[:50],
        }


class _DebugAgentState:
    """Singleton state for the in-process Python 3.14 debug agent."""

    def __init__(self) -> None:
        self.hooks_installed: bool = False
        self.orig_excepthook: Callable[..., Any] | None = None
        self.exceptions: collections.deque[dict[str, Any]] = collections.deque(maxlen=_MAX_EXCEPTIONS)
        self.exception_seq: int = 0
        self.current_frame: int = 0
        self.handles: _HandleRegistry = _HandleRegistry(_MAX_HANDLES)
        self.eval_globals: dict[str, Any] = {"__builtins__": builtins}
        self.tracer: _TraceManager = _TraceManager()
        self.breakpoints: _SoftBreakpointManager = _SoftBreakpointManager()
        self.profiler: _ProfilerManager = _ProfilerManager()
        self.watcher: _AttrWatchManager = _AttrWatchManager()
        self.global_insights: _GlobalInsightsManager = _GlobalInsightsManager()

    def install_hooks(self) -> None:
        if self.hooks_installed:
            return
        self.orig_excepthook = sys.excepthook
        sys.excepthook = self._on_unhandled_exception
        self.hooks_installed = True

    def _on_unhandled_exception(
        self,
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: types.TracebackType | None,
    ) -> None:
        self.record_exception(exc_type, exc_value, exc_tb, source="excepthook")
        if self.orig_excepthook is not None:
            self.orig_excepthook(exc_type, exc_value, exc_tb)

    def record_exception(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: types.TracebackType | None,
        source: str = "runtime",
    ) -> dict[str, Any]:
        self.exception_seq += 1
        tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        record = {
            "seq": self.exception_seq,
            "timestamp": time.time(),
            "frame": self.current_frame,
            "source": source,
            "type": exc_type.__name__ if exc_type is not None else "Exception",
            "message": _safe_repr(exc_value, 500) if exc_value is not None else "",
            "frames": _extract_tb_frames(exc_tb, max_depth=16),
            "traceback": _truncate_str(tb_text, 4000),
        }
        self.exceptions.append(record)
        return record

    def serialize_value(
        self,
        value: Any,
        depth: int = 0,
        max_depth: int = 2,
        max_items: int = 50,
        max_str_len: int = 500,
        register_handles: bool = True,
    ) -> Any:
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, str):
            return _truncate_str(value, max_str_len)
        if isinstance(value, bytes):
            return {"type": "bytes", "len": len(value), "preview": _safe_repr(value[:64], max_str_len)}

        if depth >= max_depth:
            summary: dict[str, Any] = {"type": type(value).__name__, "repr": _safe_repr(value, max_str_len)}
            if register_handles and not isinstance(value, (int, float, str, bool, bytes)):
                summary["handle"] = self.handles.register(value)
            return summary

        if isinstance(value, (list, tuple, set, frozenset)):
            seq = list(value)
            items = [
                self.serialize_value(item, depth + 1, max_depth, max_items, max_str_len, register_handles)
                for item in seq[:max_items]
            ]
            if len(seq) > max_items:
                return {
                    "type": type(value).__name__,
                    "len": len(seq),
                    "truncated": len(seq) - max_items,
                    "items": items,
                }
            return items

        if isinstance(value, dict):
            out_dict: dict[str, Any] = {}
            for idx, (k, v) in enumerate(value.items()):
                if idx >= max_items:
                    out_dict["__truncated__"] = f"+{len(value) - max_items} more keys"
                    break
                out_dict[_truncate_str(str(k), 120)] = self.serialize_value(
                    v, depth + 1, max_depth, max_items, max_str_len, register_handles
                )
            return out_dict

        obj_type = type(value)
        info: dict[str, Any] = {
            "type": obj_type.__name__,
            "module": obj_type.__module__,
            "repr": _safe_repr(value, max_str_len),
        }
        if register_handles:
            info["handle"] = self.handles.register(value)

        # UnrealPython UObject wrapper safety check before reading UE methods.
        if hasattr(obj_type, "IsValid") and callable(obj_type.IsValid):
            try:
                valid = bool(value.IsValid())
                info["ue_is_valid"] = valid
                if valid and hasattr(value, "GetName") and callable(value.GetName):
                    info["ue_name"] = str(value.GetName())
                if valid and hasattr(value, "GetClass") and callable(value.GetClass):
                    cls_obj = value.GetClass()
                    if cls_obj is not None and hasattr(cls_obj, "GetName"):
                        info["ue_class"] = str(cls_obj.GetName())
            except Exception:  # noqa: BLE001
                info["ue_is_valid"] = False
            return info

        if isinstance(value, types.ModuleType):
            info["file"] = value.__dict__.get("__file__", "")
            attrs: dict[str, Any] = {}
            shown = 0
            for key, val in value.__dict__.items():
                if key.startswith("__") and key.endswith("__"):
                    continue
                if shown >= max_items:
                    attrs["__truncated__"] = True
                    break
                attrs[key] = self.serialize_value(val, depth + 1, max_depth, max_items, max_str_len, register_handles)
                shown += 1
            info["attributes"] = attrs
            return info

        if hasattr(value, "__dict__") and isinstance(value.__dict__, dict):
            attrs = {}
            shown = 0
            for key, val in value.__dict__.items():
                if shown >= max_items:
                    attrs["__truncated__"] = f"+{len(value.__dict__) - shown} more"
                    break
                attrs[str(key)] = self.serialize_value(val, depth + 1, max_depth, max_items, max_str_len, register_handles)
                shown += 1
            info["attributes"] = attrs

        return info

    def _meta(self) -> dict[str, bool]:
        return {
            "needs_frame_tick": self.profiler.is_active() or self.global_insights.is_active(),
            "has_soft_breakpoints": self.breakpoints.has_active_breakpoints(),
        }

    def _ok(self, result: dict[str, Any]) -> str:
        return json.dumps({"ok": True, "result": result, "_meta": self._meta()}, ensure_ascii=False)

    def _err(self, code: int, message: str, hint: str = "") -> str:
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": code,
            "error": message,
            "_meta": self._meta(),
        }
        if hint:
            payload["hint"] = hint
        return json.dumps(payload, ensure_ascii=False)

    def _prepare_namespace(self, module_name: str, context: dict[str, Any]) -> tuple[bool, dict[str, Any], str]:
        if module_name:
            mod = sys.modules.get(module_name)
            if mod is None:
                return False, {}, f"Module '{module_name}' is not loaded in sys.modules."
            ns = mod.__dict__
            return True, ns, ""

        if "ue" not in self.eval_globals and "ue" in sys.modules:
            self.eval_globals["ue"] = sys.modules["ue"]
        for key in ("world", "world_id", "game_instance", "py_game_instance", "frame"):
            if key in context:
                self.eval_globals[key] = context[key]
        return True, self.eval_globals, ""

    def _handle_eval_or_exec(self, is_exec: bool, params: dict[str, Any], context: dict[str, Any]) -> str:
        code_key = "code" if is_exec else "expression"
        source = str(params.get(code_key) or params.get("code") or params.get("expression") or "")
        if not source.strip():
            return self._err(-32602, f"Missing required parameter '{code_key}'.")

        module_name = str(params.get("module") or "")
        ok_ns, ns, ns_err = self._prepare_namespace(module_name, context)
        if not ok_ns:
            return self._err(-32030, ns_err, "Call python_list_modules to see loaded module names.")

        timeout_ms = float(params.get("timeout_ms", 500.0))
        echo_to_log = bool(params.get("echo_to_log", False))
        max_depth = int(params.get("max_depth", 2))
        max_items = int(params.get("max_items", 50))
        max_str_len = int(params.get("max_str_len", 500))

        orig_stdout = sys.stdout
        orig_stderr = sys.stderr
        stdout_tee = _TeeStream(orig_stdout, echo=echo_to_log)
        stderr_tee = _TeeStream(orig_stderr, echo=echo_to_log)

        start = time.perf_counter()
        value: Any = None
        exc_record: dict[str, Any] | None = None
        succeeded = False

        sys.stdout = stdout_tee  # type: ignore[assignment]
        sys.stderr = stderr_tee  # type: ignore[assignment]
        try:
            with _EvalTimeoutGuard(timeout_ms):
                if is_exec:
                    compiled = compile(source, "<ue_debug_exec>", "exec")
                    exec(compiled, ns, ns)  # noqa: S102
                    succeeded = True
                else:
                    compiled = compile(source, "<ue_debug_eval>", "eval")
                    value = eval(compiled, ns, ns)  # noqa: S307
                    succeeded = True
        except BaseException as exc:  # noqa: BLE001
            exc_type, exc_val, exc_tb = sys.exc_info()
            exc_record = self.record_exception(exc_type, exc_val, exc_tb, source="exec" if is_exec else "eval")
            succeeded = False
        finally:
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        result: dict[str, Any] = {
            "succeeded": succeeded,
            "stdout": _truncate_str(stdout_tee.getvalue(), 8000),
            "stderr": _truncate_str(stderr_tee.getvalue(), 8000),
            "elapsed_ms": round(elapsed_ms, 3),
        }
        if succeeded and not is_exec:
            result["type"] = type(value).__name__
            result["repr"] = _safe_repr(value, max_str_len)
            result["value"] = self.serialize_value(value, 0, max_depth, max_items, max_str_len)
        if exc_record is not None:
            result["exception"] = exc_record
        return self._ok(result)

    def _handle_get_exceptions(self, params: dict[str, Any]) -> str:
        since_seq = int(params.get("since_seq", 0))
        limit = max(1, min(int(params.get("limit", 50)), 200))
        clear = bool(params.get("clear", False))

        matched = [item for item in self.exceptions if item["seq"] > since_seq]
        capped = matched[:limit]
        next_seq = capped[-1]["seq"] if capped else since_seq
        if clear:
            self.exceptions.clear()

        return self._ok(
            {
                "exceptions": capped,
                "count": len(capped),
                "next_seq": next_seq,
                "latest_seq": self.exception_seq,
                "truncated": len(matched) > len(capped),
            }
        )

    def _handle_reload(self, params: dict[str, Any]) -> str:
        modules_param = params.get("modules")
        try:
            reloader = importlib.import_module("ue_hotreload")
        except Exception as exc:  # noqa: BLE001
            return self._err(-32031, f"Failed to import ue_hotreload: {exc}")

        try:
            if isinstance(modules_param, list) and modules_param:
                module_names = [str(m) for m in modules_param]
                report = reloader.reload_modules(module_names)
            elif isinstance(modules_param, str) and modules_param.strip():
                report = reloader.reload_modules([modules_param.strip()])
            else:
                report = reloader.reload_modified()
        except Exception as exc:  # noqa: BLE001
            exc_type, exc_val, exc_tb = sys.exc_info()
            self.record_exception(exc_type, exc_val, exc_tb, source="reload")
            return self._err(-32032, f"Hot reload failed: {exc}")

        return self._ok(
            {
                "succeeded": bool(report.succeeded),
                "reloaded": list(report.reloaded),
                "failed": dict(report.failed),
                "rejected": dict(report.rejected),
                "functions_updated": int(report.functions),
                "classes_updated": int(report.classes),
                "globals_kept": int(report.kept),
                "instances_migrated": int(report.instances),
                "references_updated": int(report.references),
                "restart_required": bool(report.rejected),
            }
        )

    def _handle_inspect_object(self, params: dict[str, Any], context: dict[str, Any]) -> str:
        target = str(params.get("target") or "")
        if not target:
            return self._err(
                -32602,
                "Missing required parameter 'target'.",
                "Provide a module path (e.g. 'ue_site'), dotted object path, 'py_game_instance', 'world', or 'pyh:<id>'.",
            )

        found, obj, err_msg = _resolve_target_object(target, context, self.handles)
        if not found:
            return self._err(-32033, err_msg)

        max_depth = max(0, min(int(params.get("max_depth", 2)), 6))
        max_items = max(1, min(int(params.get("max_items", 50)), 200))
        max_str_len = max(32, min(int(params.get("max_str_len", 500)), 4000))
        attr_filter = str(params.get("attr_filter") or "").lower()
        include_callables = bool(params.get("include_callables", False))

        obj_type = type(obj)
        handle = self.handles.register(obj)
        serialized = self.serialize_value(obj, 0, max_depth, max_items, max_str_len, register_handles=True)

        callables: list[dict[str, str]] = []
        if include_callables:
            for name in dir(obj):
                if name.startswith("__") and name.endswith("__"):
                    continue
                if attr_filter and attr_filter not in name.lower():
                    continue
                if len(callables) >= max_items:
                    break
                try:
                    member = getattr(obj, name)
                except Exception:  # noqa: BLE001
                    continue
                if callable(member):
                    try:
                        sig = str(inspect.signature(member))
                    except (TypeError, ValueError):
                        sig = "(...)"
                    callables.append({"name": name, "signature": _truncate_str(sig, 200)})

        if attr_filter and isinstance(serialized, dict) and isinstance(serialized.get("attributes"), dict):
            serialized["attributes"] = {
                k: v for k, v in serialized["attributes"].items() if attr_filter in k.lower()
            }

        result: dict[str, Any] = {
            "target": target,
            "handle": handle,
            "type": obj_type.__name__,
            "module": obj_type.__module__,
            "doc": _truncate_str(inspect.getdoc(obj) or "", 400),
            "value": serialized,
        }
        if include_callables:
            result["callables"] = callables
        return self._ok(result)

    def _handle_list_modules(self, params: dict[str, Any]) -> str:
        prefix = str(params.get("prefix") or "")
        limit = max(1, min(int(params.get("limit", 100)), 500))
        include_stdlib = bool(params.get("include_stdlib", False))

        items: list[dict[str, str]] = []
        total = 0
        for name in sorted(sys.modules.keys()):
            mod = sys.modules.get(name)
            if mod is None:
                continue
            if prefix and not name.startswith(prefix):
                continue
            mod_file = str(mod.__dict__.get("__file__", "") or "")
            if not include_stdlib and not prefix:
                if not mod_file or "python314.zip" in mod_file.lower() or "\\lib\\" in mod_file.lower():
                    continue
            total += 1
            if len(items) < limit:
                items.append({"name": name, "file": mod_file})

        return self._ok(
            {
                "modules": items,
                "count": len(items),
                "total_matched": total,
                "truncated": total > len(items),
            }
        )

    def _handle_memory_stats(self) -> str:
        return self._ok(
            {
                "python_version": sys.version,
                "gc_counts": list(gc.get_count()),
                "gc_thresholds": list(gc.get_threshold()),
                "loaded_modules": len(sys.modules),
                "active_debug_handles": self.handles.active_count(),
                "buffered_exceptions": len(self.exceptions),
                "active_traces": len(self.tracer.list_targets()),
                "active_breakpoints": len(self.breakpoints.list_bps()),
                "active_watches": len(self.watcher.list_watches()),
                "profiler_active": self.profiler.is_active(),
                "global_insights_active": self.global_insights.is_active(),
            }
        )

    def _handle_trace_function(self, params: dict[str, Any], context: dict[str, Any]) -> str:
        action = str(params.get("action") or "list").lower()
        if action == "add":
            target = str(params.get("target") or "")
            found, obj, err_msg = _resolve_target_object(target, context, self.handles)
            if not found:
                return self._err(-32034, err_msg)
            resolved = _resolve_code_targets(target, obj)
            if not resolved:
                return self._err(-32034, f"Target '{target}' has no traceable Python functions, methods, classes, or module definitions.")
            emit_insights = bool(params.get("emit_insights", False))
            added = [self.tracer.add(name, code, emit_insights=emit_insights) for name, code in resolved]
            return self._ok({"action": "add", "count": len(added), "trace": added[0], "traces": added})
        if action == "remove":
            target = str(params.get("target") or "")
            removed_count = self.tracer.remove(target)
            return self._ok({"action": "remove", "target": target, "removed": removed_count > 0, "removed_count": removed_count})
        if action == "list":
            return self._ok({"action": "list", "targets": self.tracer.list_targets()})
        if action == "get_events":
            since_seq = int(params.get("since_seq", 0))
            limit = int(params.get("limit", 100))
            return self._ok(self.tracer.get_events(since_seq=since_seq, limit=limit))
        if action == "clear":
            self.tracer.clear_all()
            return self._ok({"action": "clear", "cleared": True})
        return self._err(-32602, f"Unsupported trace action '{action}'.", "Valid actions: add, remove, list, get_events, clear.")

    def _handle_soft_breakpoint(self, params: dict[str, Any], context: dict[str, Any]) -> str:
        action = str(params.get("action") or "list").lower()
        if action == "add":
            target = str(params.get("target") or "")
            found, obj, err_msg = _resolve_target_object(target, context, self.handles)
            if not found:
                return self._err(-32035, err_msg)
            code = _resolve_code_object(obj)
            if code is None:
                return self._err(-32035, f"Target '{target}' is not a Python function/method with a code object.")
            line_raw = params.get("line")
            line = int(line_raw) if line_raw is not None else None
            condition = str(params.get("condition") or "")
            pause_game = bool(params.get("pause_game", True))
            hit_limit = int(params.get("hit_limit", 1))
            bp = self.breakpoints.add(target, code, line=line, condition=condition, pause_game=pause_game, hit_limit=hit_limit)
            return self._ok({"action": "add", "breakpoint": bp})
        if action == "remove":
            bp_id = str(params.get("bp_id") or "")
            removed = self.breakpoints.remove(bp_id)
            return self._ok({"action": "remove", "bp_id": bp_id, "removed": removed})
        if action == "list":
            return self._ok({"action": "list", "breakpoints": self.breakpoints.list_bps()})
        if action == "get_hits":
            since_seq = int(params.get("since_seq", 0))
            limit = int(params.get("limit", 50))
            return self._ok(self.breakpoints.get_hits(since_seq=since_seq, limit=limit))
        if action == "clear":
            self.breakpoints.clear_all()
            return self._ok({"action": "clear", "cleared": True})
        return self._err(-32602, f"Unsupported soft_breakpoint action '{action}'.", "Valid actions: add, remove, list, get_hits, clear.")

    def _handle_profile_capture(self, params: dict[str, Any]) -> str:
        action = str(params.get("action") or "status").lower()
        if action == "start":
            duration_sec = float(params.get("duration_sec", 5.0))
            max_frames = int(params.get("max_frames", 0))
            return self._ok(self.profiler.start(duration_sec=duration_sec, max_frames=max_frames))
        if action == "stop":
            top_n = int(params.get("top_n", 30))
            sort_by = str(params.get("sort_by", "cumtime"))
            return self._ok(self.profiler.stop(top_n=top_n, sort_by=sort_by))
        if action == "status":
            return self._ok(self.profiler.status())
        if action == "get_report":
            top_n = int(params.get("top_n", 30))
            sort_by = str(params.get("sort_by", "cumtime"))
            return self._ok(self.profiler.get_report(top_n=top_n, sort_by=sort_by))
        return self._err(-32602, f"Unsupported profile action '{action}'.", "Valid actions: start, stop, status, get_report.")

    def _handle_watch_attr(self, params: dict[str, Any], context: dict[str, Any]) -> str:
        action = str(params.get("action") or "list").lower()
        if action == "add":
            target = str(params.get("target") or "")
            attr = str(params.get("attr") or "")
            found, obj, err_msg = _resolve_target_object(target, context, self.handles)
            if not found:
                return self._err(-32036, err_msg)
            ok_add, info_or_err = self.watcher.add(target, obj, attr)
            if not ok_add:
                return self._err(-32036, str(info_or_err))
            return self._ok({"action": "add", "watch": info_or_err})
        if action == "remove":
            watch_id = str(params.get("watch_id") or "")
            removed = self.watcher.remove(watch_id)
            return self._ok({"action": "remove", "watch_id": watch_id, "removed": removed})
        if action == "list":
            return self._ok({"action": "list", "watches": self.watcher.list_watches()})
        if action == "get_events":
            since_seq = int(params.get("since_seq", 0))
            limit = int(params.get("limit", 100))
            return self._ok(self.watcher.get_events(since_seq=since_seq, limit=limit))
        if action == "clear":
            self.watcher.clear_all()
            return self._ok({"action": "clear", "cleared": True})
        return self._err(-32602, f"Unsupported watch_attr action '{action}'.", "Valid actions: add, remove, list, get_events, clear.")

    def _handle_insights_capture(self, params: dict[str, Any]) -> str:
        action = str(params.get("action") or "status").lower()
        if action == "start":
            duration_sec = float(params.get("duration_sec", 5.0))
            include_prefixes = params.get("include_prefixes")
            exclude_prefixes = params.get("exclude_prefixes")
            include_stdlib = bool(params.get("include_stdlib", False))
            return self._ok(
                self.global_insights.start(
                    duration_sec=duration_sec,
                    include_prefixes=include_prefixes if isinstance(include_prefixes, list) else None,
                    exclude_prefixes=exclude_prefixes if isinstance(exclude_prefixes, list) else None,
                    include_stdlib=include_stdlib,
                )
            )
        if action == "stop":
            return self._ok(self.global_insights.stop())
        if action == "status":
            return self._ok(self.global_insights.status())
        return self._err(-32602, f"Unsupported insights_capture action '{action}'.", "Valid actions: start, stop, status.")

    def handle_rpc(self, method: str, params_json: str, context: dict[str, Any]) -> str:
        if "frame" in context:
            frame_val = int(context["frame"])
            self.current_frame = frame_val
            self.tracer.set_frame_counter(frame_val)
            self.breakpoints.set_frame_counter(frame_val)
            self.watcher.set_frame_counter(frame_val)

        try:
            params: dict[str, Any] = json.loads(params_json) if params_json else {}
        except json.JSONDecodeError as exc:
            return self._err(-32700, f"Invalid JSON params: {exc}")

        if method == "python.eval":
            return self._handle_eval_or_exec(False, params, context)
        if method == "python.exec":
            return self._handle_eval_or_exec(True, params, context)
        if method == "python.get_exceptions":
            return self._handle_get_exceptions(params)
        if method == "python.reload":
            return self._handle_reload(params)
        if method == "python.inspect_object":
            return self._handle_inspect_object(params, context)
        if method == "python.list_modules":
            return self._handle_list_modules(params)
        if method == "python.memory_stats":
            return self._handle_memory_stats()
        if method == "python.trace_function":
            return self._handle_trace_function(params, context)
        if method == "python.soft_breakpoint":
            return self._handle_soft_breakpoint(params, context)
        if method == "python.profile_capture":
            return self._handle_profile_capture(params)
        if method == "python.watch_attr":
            return self._handle_watch_attr(params, context)
        if method == "python.insights_capture":
            return self._handle_insights_capture(params)

        return self._err(-32601, f"Unknown python RPC method: {method}")


_AGENT = _DebugAgentState()


def install_hooks() -> bool:
    _AGENT.install_hooks()
    return True


def on_frame_tick(delta_sec: float, frame_counter: int) -> bool:
    _AGENT.current_frame = frame_counter
    _AGENT.tracer.set_frame_counter(frame_counter)
    _AGENT.breakpoints.set_frame_counter(frame_counter)
    _AGENT.watcher.set_frame_counter(frame_counter)
    prof_active = _AGENT.profiler.on_frame_tick(delta_sec, frame_counter)
    insights_active = _AGENT.global_insights.on_frame_tick()
    return prof_active or insights_active


def consume_pause_request() -> bool:
    return _AGENT.breakpoints.consume_pause_request()


def handle_rpc(method: str, params_json: str, context: dict[str, Any] | None = None) -> str:
    return _AGENT.handle_rpc(method, params_json, context or {})
