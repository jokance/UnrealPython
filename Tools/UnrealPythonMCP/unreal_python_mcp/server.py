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
    def viewport_capture(
        world_id: str = "",
        max_width: int = 1280,
        include_ui: bool = True,
        include_base64: bool = False,
        session_id: str = "",
    ) -> str:
        """Capture the active game viewport (including Slate/UMG UI by default) to PNG under Saved/UnrealPythonDebug/captures/."""
        params = {
            "world_id": world_id,
            "max_width": max_width,
            "include_ui": include_ui,
            "include_base64": include_base64,
        }
        return _run_rpc("viewport_capture", "readonly", "viewport.capture", params, session_id=session_id, timeout_sec=20.0)

    @mcp.tool()
    def input_simulate(
        action: str,
        world_id: str = "",
        key: str = "",
        value: float = 0.0,
        widget: str = "",
        x: float | None = None,
        y: float | None = None,
        button: str = "LeftMouseButton",
        player_index: int = 0,
        session_id: str = "",
    ) -> str:
        """Simulate player input: key_press, key_down, key_up, axis, click_widget, click_screen."""
        params: dict[str, Any] = {
            "action": action,
            "world_id": world_id,
            "key": key,
            "value": value,
            "widget": widget,
            "button": button,
            "player_index": player_index,
        }
        if x is not None and y is not None:
            params["x"] = x
            params["y"] = y
        return _run_rpc("input_simulate", "debug", "input.simulate", params, session_id=session_id)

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
        since_seq: int = 0,
        limit: int = 100,
        world_id: str = "",
        session_id: str = "",
    ) -> str:
        """Non-blocking Python 3.14 sys.monitoring function tracer. Actions: add, remove, list, get_events, clear."""
        params = {
            "action": action,
            "target": target,
            "since_seq": since_seq,
            "limit": limit,
            "world_id": world_id,
        }
        required_mode = "readonly" if action.lower() in ("list", "get_events") else "debug"
        return _run_rpc("python_trace_function", required_mode, "python.trace_function", params, session_id=session_id)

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
