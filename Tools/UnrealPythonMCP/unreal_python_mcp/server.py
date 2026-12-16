"""FastMCP server exposing UnrealPython runtime gameplay debugging tools (Phases 1-3)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from unreal_python_mcp.session_manager import DebugBridgeError, SessionManager


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2)


def create_server(saved_dir: Path | None = None, permission_mode: str = "debug") -> tuple[FastMCP, SessionManager]:
    manager = SessionManager(saved_dir=saved_dir, permission_mode=permission_mode)
    mcp = FastMCP(
        name="UnrealPythonRuntimeDebug",
        instructions=(
            "Runtime debugging MCP for UnrealPython (Python 3.14 gameplay logic inside Unreal Engine). "
            "Use runtime_list_sessions and runtime_get_status first to inspect active PIE/Standalone/DS/mobile sessions, "
            "log_query and python_get_exceptions to diagnose errors, python_reload after editing scripts, "
            "world_query_actors/actor_inspect/ui_inspect_widgets/viewport_capture to inspect live gameplay and UMG state, "
            "and python_trace_function/python_soft_breakpoint/python_profile_capture for low-overhead Python 3.14 diagnostics."
        ),
    )

    def _run_rpc(
        tool_name: str,
        required_mode: str,
        method: str,
        params: dict[str, Any],
        session_id: str = "",
        timeout_sec: float = 15.0,
    ) -> str:
        try:
            manager.check_permission(required_mode, tool_name)
            result = manager.call_rpc(method, params=params, session_id=session_id, timeout_sec=timeout_sec)
            return _dump({"ok": True, **result})
        except DebugBridgeError as exc:
            return _dump(exc.to_dict())

    # ------------------------------------------------------------------
    # Phase 1: Session Discovery, Status, Logs, Exceptions, Reload, Eval
    # ------------------------------------------------------------------

    @mcp.tool()
    def runtime_list_sessions() -> str:
        """List all discovered local and connected remote UnrealPythonDebug runtime sessions."""
        sessions = manager.refresh_sessions()
        return _dump(
            {
                "ok": True,
                "permission_mode": manager.permission_mode,
                "saved_dir": str(manager.saved_dir),
                "count": len(sessions),
                "sessions": [s.to_summary() for s in sessions],
            }
        )

    @mcp.tool()
    def runtime_connect_remote(
        host: str = "127.0.0.1",
        port: int = 19876,
        token: str = "",
        alias: str = "",
    ) -> str:
        """Connect to a remote UnrealPythonDebug runtime (e.g. Android via adb forward, iOS, or Dedicated Server)."""
        try:
            session = manager.connect_remote(host=host, port=port, token=token, alias=alias)
            return _dump({"ok": True, "session": session.to_summary()})
        except DebugBridgeError as exc:
            return _dump(exc.to_dict())

    @mcp.tool()
    def runtime_get_status(session_id: str = "") -> str:
        """Get runtime status: worlds, NetMode, pause/time dilation, FPS, frame counter, Python VM & owned UObjects count."""
        return _run_rpc("runtime_get_status", "readonly", "runtime.status", {}, session_id=session_id)

    @mcp.tool()
    def log_query(
        since_seq: int = 0,
        category: str = "",
        min_verbosity: str = "",
        contains: str = "",
        regex: str = "",
        limit: int = 200,
        session_id: str = "",
    ) -> str:
        """Query Unreal Engine & UnrealPython runtime logs incrementally with cursor pagination (`since_seq`)."""
        params = {
            "since_seq": since_seq,
            "category": category,
            "min_verbosity": min_verbosity,
            "contains": contains,
            "regex": regex,
            "limit": limit,
        }
        return _run_rpc("log_query", "readonly", "log.query", params, session_id=session_id)

    @mcp.tool()
    def python_get_exceptions(
        since_seq: int = 0,
        limit: int = 50,
        clear: bool = False,
        session_id: str = "",
    ) -> str:
        """Get structured Python runtime exceptions captured by sys.excepthook and debug evaluations."""
        params = {"since_seq": since_seq, "limit": limit, "clear": clear}
        return _run_rpc("python_get_exceptions", "readonly", "python.get_exceptions", params, session_id=session_id)

    @mcp.tool()
    def python_reload(
        modules: list[str] | None = None,
        session_id: str = "",
    ) -> str:
        """Trigger UnrealPython in-place hot reload (`ue_hotreload`). Omit `modules` to reload all modified scripts."""
        params: dict[str, Any] = {}
        if modules:
            params["modules"] = modules
        return _run_rpc("python_reload", "debug", "python.reload", params, session_id=session_id, timeout_sec=30.0)

    @mcp.tool()
    def python_eval(
        expression: str,
        module: str = "",
        world_id: str = "",
        timeout_ms: float = 500.0,
        max_depth: int = 2,
        max_items: int = 50,
        max_str_len: int = 500,
        session_id: str = "",
    ) -> str:
        """Evaluate a Python expression on GameThread inside the live Python 3.14 VM with soft-timeout protection."""
        params = {
            "expression": expression,
            "module": module,
            "world_id": world_id,
            "timeout_ms": timeout_ms,
            "max_depth": max_depth,
            "max_items": max_items,
            "max_str_len": max_str_len,
        }
        return _run_rpc("python_eval", "debug", "python.eval", params, session_id=session_id)

    @mcp.tool()
    def python_exec(
        code: str,
        module: str = "",
        world_id: str = "",
        timeout_ms: float = 1000.0,
        echo_to_log: bool = False,
        session_id: str = "",
    ) -> str:
        """Execute multi-statement Python code on GameThread (requires --mode full)."""
        params = {
            "code": code,
            "module": module,
            "world_id": world_id,
            "timeout_ms": timeout_ms,
            "echo_to_log": echo_to_log,
        }
        return _run_rpc("python_exec", "full", "python.exec", params, session_id=session_id)

    @mcp.tool()
    def console_exec(
        command: str = "",
        cvar: str = "",
        cvar_value: str | None = None,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Execute an Unreal console command (or read/write a CVar) and return captured output."""
        params: dict[str, Any] = {"command": command, "cvar": cvar, "world_id": world_id}
        if cvar_value is not None:
            params["cvar_value"] = cvar_value
        required_mode = "readonly" if (cvar and cvar_value is None and not command) else "debug"
        return _run_rpc("console_exec", required_mode, "console.exec", params, session_id=session_id)

    # ------------------------------------------------------------------
    # Phase 2: World, Actor, UI, Viewport Capture, Control, Input, Memory
    # ------------------------------------------------------------------

    @mcp.tool()
    def runtime_control(
        action: str,
        world_id: str = "",
        frames: int = 1,
        scale: float = 1.0,
        session_id: str = "",
    ) -> str:
        """Control game execution: pause, resume, step_frames, set_time_dilation, restart_level, start_pie, stop_pie."""
        params = {
            "action": action,
            "world_id": world_id,
            "frames": frames,
            "scale": scale,
        }
        return _run_rpc("runtime_control", "debug", "runtime.control", params, session_id=session_id)

    @mcp.tool()
    def runtime_wait_for(
        kind: str,
        target: str,
        category: str = "",
        since_seq: int = 0,
        world_id: str = "",
        timeout_sec: float = 10.0,
        poll_interval_ms: int = 150,
        session_id: str = "",
    ) -> str:
        """Wait for a runtime condition without manual polling loops. Kinds: log_contains, widget_visible, actor_exists, python_expr."""
        try:
            required = "debug" if kind.lower().strip() == "python_expr" else "readonly"
            manager.check_permission(required, "runtime_wait_for")
            result = manager.wait_for(
                kind=kind,
                target=target,
                category=category,
                since_seq=since_seq,
                world_id=world_id,
                timeout_sec=timeout_sec,
                poll_interval_ms=poll_interval_ms,
                session_id=session_id,
            )
            return _dump({"ok": True, **result})
        except DebugBridgeError as exc:
            return _dump(exc.to_dict())

    @mcp.tool()
    def world_query_actors(
        world_id: str = "",
        class_filter: str = "",
        name_filter: str = "",
        tag_filter: str = "",
        near_x: float | None = None,
        near_y: float | None = None,
        near_z: float | None = None,
        radius: float = 0.0,
        offset: int = 0,
        limit: int = 50,
        session_id: str = "",
    ) -> str:
        """Query live Actors in a World with class/name/tag/spatial filters and pagination."""
        params: dict[str, Any] = {
            "world_id": world_id,
            "class_filter": class_filter,
            "name_filter": name_filter,
            "tag_filter": tag_filter,
            "offset": offset,
            "limit": limit,
        }
        if near_x is not None and near_y is not None and near_z is not None and radius > 0.0:
            params["near_location"] = {"x": near_x, "y": near_y, "z": near_z}
            params["radius"] = radius
        return _run_rpc("world_query_actors", "readonly", "world.query_actors", params, session_id=session_id)

    @mcp.tool()
    def actor_inspect(
        actor: str,
        world_id: str = "",
        property_filter: str = "",
        max_properties: int = 60,
        max_str_len: int = 400,
        session_id: str = "",
    ) -> str:
        """Inspect a live Actor's transform, tags, components, and bounded reflected UProperties."""
        params = {
            "actor": actor,
            "world_id": world_id,
            "property_filter": property_filter,
            "max_properties": max_properties,
            "max_str_len": max_str_len,
        }
        return _run_rpc("actor_inspect", "readonly", "actor.inspect", params, session_id=session_id)

    @mcp.tool()
    def actor_set_property(
        actor: str,
        property: str,
        value: str,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Set a reflected UProperty on a live Actor via Unreal property text import (debug mode)."""
        params = {
            "actor": actor,
            "property": property,
            "value": value,
            "world_id": world_id,
        }
        return _run_rpc("actor_set_property", "debug", "actor.set_property", params, session_id=session_id)

    @mcp.tool()
    def actor_teleport(
        actor: str,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        pitch: float | None = None,
        yaw: float | None = None,
        roll: float | None = None,
        sweep: bool = False,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Move and/or rotate a live Actor cleanly using SetActorLocationAndRotation (debug mode)."""
        params: dict[str, Any] = {"actor": actor, "sweep": sweep, "world_id": world_id}
        if x is not None or y is not None or z is not None:
            loc: dict[str, float] = {}
            if x is not None:
                loc["x"] = x
            if y is not None:
                loc["y"] = y
            if z is not None:
                loc["z"] = z
            params["location"] = loc
        if pitch is not None or yaw is not None or roll is not None:
            rot: dict[str, float] = {}
            if pitch is not None:
                rot["pitch"] = pitch
            if yaw is not None:
                rot["yaw"] = yaw
            if roll is not None:
                rot["roll"] = roll
            params["rotation"] = rot
        return _run_rpc("actor_teleport", "debug", "actor.teleport", params, session_id=session_id)

    @mcp.tool()
    def ui_inspect_widgets(
        world_id: str = "",
        include_non_viewport: bool = False,
        name_filter: str = "",
        max_depth: int = 4,
        max_widgets: int = 200,
        session_id: str = "",
    ) -> str:
        """Inspect active UMG UUserWidget hierarchy, visibility, screen geometry, focus, and text content."""
        params = {
            "world_id": world_id,
            "include_non_viewport": include_non_viewport,
            "name_filter": name_filter,
            "max_depth": max_depth,
            "max_widgets": max_widgets,
        }
        return _run_rpc("ui_inspect_widgets", "readonly", "ui.inspect_widgets", params, session_id=session_id)

    @mcp.tool()
    def ui_set_text(
        widget: str,
        text: str,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Set text on an EditableTextBox, EditableText, MultiLineEditableTextBox, TextBlock, or RichTextBlock (broadcasting OnTextChanged)."""
        params = {"widget": widget, "text": text, "world_id": world_id}
        return _run_rpc("ui_set_text", "debug", "ui.set_text", params, session_id=session_id)

    @mcp.tool()
    def viewport_capture(
        world_id: str = "",
        max_width: int = 1280,
        include_ui: bool = True,
        annotate_widgets: bool = False,
        highlight_actors: list[str] | None = None,
        include_base64: bool = False,
        session_id: str = "",
    ) -> str:
        """Capture the active game viewport (with Slate/UMG UI and optional numbered widget/actor bounding-box annotations)."""
        params: dict[str, Any] = {
            "world_id": world_id,
            "max_width": max_width,
            "include_ui": include_ui,
            "annotate_widgets": annotate_widgets,
            "include_base64": include_base64,
        }
        if highlight_actors:
            params["highlight_actors"] = highlight_actors
        return _run_rpc("viewport_capture", "readonly", "viewport.capture", params, session_id=session_id, timeout_sec=20.0)

    @mcp.tool()
    def input_simulate(
        action: str,
        world_id: str = "",
        key: str = "",
        value: float = 0.0,
        widget: str = "",
        text: str = "",
        x: float | None = None,
        y: float | None = None,
        button: str = "LeftMouseButton",
        player_index: int = 0,
        session_id: str = "",
    ) -> str:
        """Simulate player input: key_press, key_down, key_up, axis, click_widget, click_screen, type_text."""
        params: dict[str, Any] = {
            "action": action,
            "world_id": world_id,
            "key": key,
            "value": value,
            "widget": widget,
            "text": text,
            "button": button,
            "player_index": player_index,
        }
        if x is not None and y is not None:
            params["x"] = x
            params["y"] = y
        return _run_rpc("input_simulate", "debug", "input.simulate", params, session_id=session_id)

    @mcp.tool()
    def net_inspect_replication(
        world_id: str = "",
        class_filter: str = "",
        name_filter: str = "",
        limit: int = 60,
        session_id: str = "",
    ) -> str:
        """Inspect UNetDriver connections (ping/bandwidth/owner) and replicated Actors (Role/RemoteRole/NetDormancy/Frequency)."""
        params = {
            "world_id": world_id,
            "class_filter": class_filter,
            "name_filter": name_filter,
            "limit": limit,
        }
        return _run_rpc("net_inspect_replication", "readonly", "net.inspect_replication", params, session_id=session_id)

    @mcp.tool()
    def net_diff_actor(
        actor: str,
        session_a: str,
        session_b: str,
        world_id_a: str = "",
        world_id_b: str = "",
        property_filter: str = "",
        max_properties: int = 120,
    ) -> str:
        """Compare a replicated Actor's transform and reflected UProperties across two live sessions (e.g. DedicatedServer vs Client)."""
        try:
            manager.check_permission("readonly", "net_diff_actor")
            result = manager.diff_actor(
                actor=actor,
                session_a=session_a,
                session_b=session_b,
                world_id_a=world_id_a,
                world_id_b=world_id_b,
                property_filter=property_filter,
                max_properties=max_properties,
            )
            return _dump({"ok": True, **result})
        except DebugBridgeError as exc:
            return _dump(exc.to_dict())

    @mcp.tool()
    def python_inspect_object(
        target: str,
        world_id: str = "",
        max_depth: int = 2,
        max_items: int = 50,
        max_str_len: int = 500,
        attr_filter: str = "",
        include_callables: bool = False,
        session_id: str = "",
    ) -> str:
        """Inspect a Python module, dotted path, context shortcut (`py_game_instance`/`world`), or `pyh:<id>` handle."""
        params = {
            "target": target,
            "world_id": world_id,
            "max_depth": max_depth,
            "max_items": max_items,
            "max_str_len": max_str_len,
            "attr_filter": attr_filter,
            "include_callables": include_callables,
        }
        return _run_rpc("python_inspect_object", "readonly", "python.inspect_object", params, session_id=session_id)

    @mcp.tool()
    def python_list_modules(
        prefix: str = "",
        limit: int = 100,
        include_stdlib: bool = False,
        session_id: str = "",
    ) -> str:
        """List loaded Python modules inside the UnrealPython 3.14 VM."""
        params = {"prefix": prefix, "limit": limit, "include_stdlib": include_stdlib}
        return _run_rpc("python_list_modules", "readonly", "python.list_modules", params, session_id=session_id)

    @mcp.tool()
    def python_inspect_memory(sample_limit: int = 50, session_id: str = "") -> str:
        """Inspect UnrealPython PythonOwnedObjects histogram, sample UObjects, Python GC counts, and debug handles."""
        params = {"sample_limit": sample_limit}
        return _run_rpc("python_inspect_memory", "readonly", "python.inspect_memory", params, session_id=session_id)

    # ------------------------------------------------------------------
    # Phase 3: sys.monitoring Function Tracing, Soft Breakpoints, Profiler
    # ------------------------------------------------------------------

    @mcp.tool()
    def python_trace_function(
        action: str = "list",
        target: str = "",
        emit_insights: bool = False,
        since_seq: int = 0,
        limit: int = 100,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Non-blocking Python 3.14 sys.monitoring tracer for a function, method, class, or entire module (with optional Unreal Insights CPU scopes). Actions: add, remove, list, get_events, clear."""
        params = {
            "action": action,
            "target": target,
            "emit_insights": emit_insights,
            "since_seq": since_seq,
            "limit": limit,
            "world_id": world_id,
        }
        required_mode = "readonly" if action.lower() in ("list", "get_events") else "debug"
        return _run_rpc("python_trace_function", required_mode, "python.trace_function", params, session_id=session_id)

    @mcp.tool()
    def python_insights_capture(
        action: str = "status",
        duration_sec: float = 5.0,
        include_prefixes: list[str] | None = None,
        exclude_prefixes: list[str] | None = None,
        include_stdlib: bool = False,
        session_id: str = "",
    ) -> str:
        """Short-window global project-script Unreal Insights CPU call-tree capture (auto-filters stdlib via PEP 669 DISABLE). Actions: start, stop, status."""
        params: dict[str, Any] = {
            "action": action,
            "duration_sec": duration_sec,
            "include_stdlib": include_stdlib,
        }
        if include_prefixes:
            params["include_prefixes"] = include_prefixes
        if exclude_prefixes:
            params["exclude_prefixes"] = exclude_prefixes
        required_mode = "readonly" if action.lower() == "status" else "debug"
        return _run_rpc("python_insights_capture", required_mode, "python.insights_capture", params, session_id=session_id)

    @mcp.tool()
    def python_watch_attr(
        action: str = "list",
        target: str = "",
        attr: str = "",
        watch_id: str = "",
        since_seq: int = 0,
        limit: int = 100,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Watch mutations to an object attribute or module global (recording old/new values + caller stack). Actions: add, remove, list, get_events, clear."""
        params = {
            "action": action,
            "target": target,
            "attr": attr,
            "watch_id": watch_id,
            "since_seq": since_seq,
            "limit": limit,
            "world_id": world_id,
        }
        required_mode = "readonly" if action.lower() in ("list", "get_events") else "debug"
        return _run_rpc("python_watch_attr", required_mode, "python.watch_attr", params, session_id=session_id)

    @mcp.tool()
    def python_soft_breakpoint(
        action: str = "list",
        target: str = "",
        bp_id: str = "",
        line: int | None = None,
        condition: str = "",
        pause_game: bool = True,
        hit_limit: int = 1,
        since_seq: int = 0,
        limit: int = 50,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Conditional non-blocking soft breakpoints: captures stack/locals snapshot and optionally pauses World without deadlocking GameThread."""
        params: dict[str, Any] = {
            "action": action,
            "target": target,
            "bp_id": bp_id,
            "condition": condition,
            "pause_game": pause_game,
            "hit_limit": hit_limit,
            "since_seq": since_seq,
            "limit": limit,
            "world_id": world_id,
        }
        if line is not None:
            params["line"] = line
        required_mode = "readonly" if action.lower() in ("list", "get_hits") else "debug"
        return _run_rpc("python_soft_breakpoint", required_mode, "python.soft_breakpoint", params, session_id=session_id)

    @mcp.tool()
    def python_profile_capture(
        action: str = "status",
        duration_sec: float = 5.0,
        max_frames: int = 0,
        top_n: int = 30,
        sort_by: str = "cumtime",
        session_id: str = "",
    ) -> str:
        """Profile runtime Python hotspots, per-frame delta spikes, and GC deltas. Actions: start, stop, status, get_report."""
        params = {
            "action": action,
            "duration_sec": duration_sec,
            "max_frames": max_frames,
            "top_n": top_n,
            "sort_by": sort_by,
        }
        required_mode = "readonly" if action.lower() in ("status", "get_report") else "debug"
        return _run_rpc("python_profile_capture", required_mode, "python.profile_capture", params, session_id=session_id)

    # ------------------------------------------------------------------
    # MCP Resources (live read-only snapshots)
    # ------------------------------------------------------------------

    @mcp.resource("ue://sessions")
    def resource_sessions() -> str:
        """Current list of discovered local and connected remote UnrealPythonDebug sessions."""
        return runtime_list_sessions()

    @mcp.resource("ue://status")
    def resource_status() -> str:
        """Runtime status of the default active UnrealPythonDebug session."""
        return runtime_get_status()

    @mcp.resource("ue://logs/recent")
    def resource_recent_logs() -> str:
        """Recent 100 log entries from the default active session (or crash cache)."""
        return log_query(limit=100)

    @mcp.resource("ue://exceptions/recent")
    def resource_recent_exceptions() -> str:
        """Recent 30 structured Python exceptions from the default active session (or crash cache)."""
        return python_get_exceptions(limit=30)

    # ------------------------------------------------------------------
    # MCP Prompts (reusable AI debugging playbooks)
    # ------------------------------------------------------------------

    @mcp.prompt()
    def diagnose_recent_errors() -> str:
        """Playbook to diagnose recent runtime Python/UE errors and inspect offending state."""
        return (
            "1. Call `runtime_list_sessions` and `runtime_get_status` to confirm the target UE instance.\n"
            "2. Call `python_get_exceptions(limit=20)` and `log_query(min_verbosity='Warning', limit=100)`.\n"
            "3. For the latest exception, inspect the failing module/object with `python_inspect_object` and verify UObject validity.\n"
            "4. Summarize root cause, affected file/line, and propose a minimal fix."
        )

    @mcp.prompt()
    def hot_reload_and_verify(module_name: str = "") -> str:
        """Playbook to hot-reload modified Python gameplay scripts and verify runtime behavior."""
        target = f"modules=['{module_name}']" if module_name else "all modified modules"
        return (
            f"1. Call `python_reload` for {target} and check `succeeded`, `rejected`, and `failed`.\n"
            "2. If `restart_required` is true, report why the change was rejected instead of assuming it took effect.\n"
            "3. Otherwise verify the updated behavior with `python_eval`, `ui_inspect_widgets`, or `viewport_capture(annotate_widgets=True)`.\n"
            "4. Confirm `python_get_exceptions` shows no new runtime exceptions."
        )

    @mcp.prompt()
    def profile_frame_spikes(duration_sec: float = 5.0) -> str:
        """Playbook to capture runtime Python CPU hotspots, frame spikes, and memory/GC telemetry."""
        return (
            f"1. Call `python_profile_capture(action='start', duration_sec={duration_sec})`.\n"
            "2. Call `python_inspect_memory` to record `PythonOwnedObjects` and GC counts.\n"
            f"3. After {duration_sec}s, call `python_profile_capture(action='stop', top_n=25)`.\n"
            "4. Highlight top `cumtime_ms`/`tottime_ms` hotspots, peak frame spikes, and any growing `PythonOwnedObjects` classes."
        )

    @mcp.prompt()
    def debug_multiplayer_desync(actor_name: str) -> str:
        """Playbook to investigate replication mismatch between DedicatedServer and Client sessions."""
        return (
            "1. Call `runtime_list_sessions` to identify the DedicatedServer session and Client session IDs.\n"
            f"2. Call `net_inspect_replication(name_filter='{actor_name}')` on both sessions to check NetRole, Owner, and NetDormancy.\n"
            f"3. Call `net_diff_actor(actor='{actor_name}', session_a=<server_sid>, session_b=<client_sid>)`.\n"
            "4. Report diverging properties/transform deltas and inspect the corresponding Python gameplay logic."
        )

    return mcp, manager


def main() -> None:
    parser = argparse.ArgumentParser(description="UnrealPython Runtime Debug MCP Server")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http", "sse"),
        default="stdio",
        help="MCP transport protocol (default: stdio)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP/SSE bind host")
    parser.add_argument("--port", type=int, default=8765, help="HTTP/SSE bind port")
    parser.add_argument(
        "--mode",
        choices=("readonly", "debug", "full"),
        default="debug",
        help="Permission mode: readonly | debug (default) | full",
    )
    parser.add_argument(
        "--saved-dir",
        type=Path,
        default=None,
        help="Path to Saved/UnrealPythonDebug discovery directory",
    )
    args = parser.parse_args()

    mcp, _manager = create_server(saved_dir=args.saved_dir, permission_mode=args.mode)
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.settings.host = args.host
        mcp.settings.port = args.port
        mcp.run(transport=args.transport)


if __name__ == "__main__":
    main()
