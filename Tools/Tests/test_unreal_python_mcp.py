"""Unit tests for ue_debug_agent.py and the external UnrealPythonMCP server."""

from __future__ import annotations

import asyncio
import http.server
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGIN_ROOT / "Content" / "Python"))
sys.path.insert(0, str(PLUGIN_ROOT / "Tools" / "UnrealPythonMCP"))

import ue_debug_agent  # noqa: E402
from unreal_python_mcp.server import create_server  # noqa: E402
from unreal_python_mcp.session_manager import DebugBridgeError, SessionManager  # noqa: E402


def _call_agent(method: str, params: dict[str, Any] | None = None, context: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = ue_debug_agent.handle_rpc(method, json.dumps(params or {}), context or {"frame": 42})
    return json.loads(raw)


class UeDebugAgentUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        ue_debug_agent.install_hooks()
        _call_agent("python.trace_function", {"action": "clear"})
        _call_agent("python.soft_breakpoint", {"action": "clear"})
        _call_agent("python.get_exceptions", {"clear": True})

    def tearDown(self) -> None:
        _call_agent("python.trace_function", {"action": "clear"})
        _call_agent("python.soft_breakpoint", {"action": "clear"})

    def test_eval_exec_and_timeout_guard(self) -> None:
        res = _call_agent("python.eval", {"expression": "2 + 40"})
        self.assertTrue(res["ok"])
        self.assertTrue(res["result"]["succeeded"])
        self.assertEqual(res["result"]["value"], 42)

        exec_res = _call_agent("python.exec", {"code": "x_test_val = 123\nprint('hello_from_exec')"})
        self.assertTrue(exec_res["ok"])
        self.assertTrue(exec_res["result"]["succeeded"])
        self.assertIn("hello_from_exec", exec_res["result"]["stdout"])

        eval_x = _call_agent("python.eval", {"expression": "x_test_val"})
        self.assertEqual(eval_x["result"]["value"], 123)

        # Infinite loop must be interrupted by soft timeout guard.
        loop_res = _call_agent("python.exec", {"code": "while True:\n    pass", "timeout_ms": 80})
        self.assertTrue(loop_res["ok"])
        self.assertFalse(loop_res["result"]["succeeded"])
        self.assertEqual(loop_res["result"]["exception"]["type"], "TimeoutError")

    def test_exception_ring_buffer(self) -> None:
        _call_agent("python.eval", {"expression": "1 / 0"})
        excs = _call_agent("python.get_exceptions", {"since_seq": 0, "limit": 10})
        self.assertTrue(excs["ok"])
        self.assertGreaterEqual(excs["result"]["count"], 1)
        last = excs["result"]["exceptions"][-1]
        self.assertEqual(last["type"], "ZeroDivisionError")
        self.assertIn("ZeroDivisionError", last["traceback"])

    def test_inspect_object_and_handle_resolution(self) -> None:
        class _DummyState:
            def __init__(self) -> None:
                self.hp = 100
                self.inventory = ["sword", "potion"]

            def heal(self, amount: int) -> int:
                self.hp += amount
                return self.hp

        dummy = _DummyState()
        mod = types.ModuleType("_upy_test_dummy_mod")
        mod.state = dummy  # type: ignore[attr-defined]
        sys.modules["_upy_test_dummy_mod"] = mod
        try:
            insp = _call_agent("python.inspect_object", {"target": "_upy_test_dummy_mod.state", "include_callables": True})
            self.assertTrue(insp["ok"])
            self.assertEqual(insp["result"]["value"]["attributes"]["hp"], 100)
            handle = insp["result"]["handle"]
            self.assertTrue(handle.startswith("pyh:"))
            self.assertTrue(any(c["name"] == "heal" for c in insp["result"]["callables"]))

            by_handle = _call_agent("python.inspect_object", {"target": handle})
            self.assertTrue(by_handle["ok"])
            self.assertEqual(by_handle["result"]["value"]["attributes"]["hp"], 100)
        finally:
            sys.modules.pop("_upy_test_dummy_mod", None)

    def test_trace_function_and_soft_breakpoint(self) -> None:
        mod = types.ModuleType("_upy_test_trace_mod")

        def compute_damage(base: int, mult: int = 2) -> int:
            total = base * mult
            return total

        mod.compute_damage = compute_damage  # type: ignore[attr-defined]
        sys.modules["_upy_test_trace_mod"] = mod
        try:
            add_trace = _call_agent("python.trace_function", {"action": "add", "target": "_upy_test_trace_mod.compute_damage"})
            self.assertTrue(add_trace["ok"])

            self.assertEqual(compute_damage(10, 3), 30)

            events = _call_agent("python.trace_function", {"action": "get_events"})
            self.assertTrue(events["ok"])
            ev_types = [e["event"] for e in events["result"]["events"]]
            self.assertIn("call", ev_types)
            self.assertIn("return", ev_types)
            _call_agent("python.trace_function", {"action": "clear"})

            add_bp = _call_agent(
                "python.soft_breakpoint",
                {
                    "action": "add",
                    "target": "_upy_test_trace_mod.compute_damage",
                    "condition": "base > 50",
                    "pause_game": True,
                    "hit_limit": 1,
                },
            )
            self.assertTrue(add_bp["ok"])

            compute_damage(10, 2)  # condition false
            self.assertFalse(ue_debug_agent.consume_pause_request())

            compute_damage(60, 2)  # condition true
            self.assertTrue(ue_debug_agent.consume_pause_request())
            hits = _call_agent("python.soft_breakpoint", {"action": "get_hits"})
            self.assertEqual(hits["result"]["count"], 1)
            self.assertEqual(hits["result"]["hits"][0]["stack"][0]["locals"]["base"], "60")
        finally:
            sys.modules.pop("_upy_test_trace_mod", None)

    def test_profiler_capture(self) -> None:
        start = _call_agent("python.profile_capture", {"action": "start", "duration_sec": 5.0, "max_frames": 3})
        self.assertTrue(start["ok"])
        self.assertTrue(start["result"]["active"])
        self.assertTrue(start["_meta"]["needs_frame_tick"])

        for i in range(3):
            sum(range(1000))
            still_running = ue_debug_agent.on_frame_tick(0.016 + i * 0.005, 100 + i)
            if i < 2:
                self.assertTrue(still_running)
            else:
                self.assertFalse(still_running)

        report = _call_agent("python.profile_capture", {"action": "get_report", "top_n": 10})
        self.assertTrue(report["ok"])
        self.assertEqual(report["result"]["frames_captured"], 3)
        self.assertGreaterEqual(len(report["result"]["peak_frames"]), 3)


class _MockBridgeHandler(http.server.BaseHTTPRequestHandler):
    expected_token = "secret-token-123"
    log_entries = [{"seq": 1, "frame": 10, "category": "LogUnrealPython", "verbosity": "Log", "message": "boot ok"}]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {self.expected_token}":
            self._send_json(401, {"error": "Unauthorized"})
            return
        if self.path == "/health":
            self._send_json(200, {"ok": True, "session_id": "upy-mock-1", "pid": 9999})
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {self.expected_token}":
            self._send_json(401, {"error": "Unauthorized"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        method = body["method"]
        req_id = body.get("id")
        if method == "log.query":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"entries": self.log_entries, "count": 1, "latest_seq": 1}})
            return
        if method == "runtime.status":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"pid": 9999, "worlds": []}})
            return
        self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {"echo_method": method}})


class ExternalMcpServerUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.saved_dir = Path(self._tmp.name)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockBridgeHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        (self.saved_dir / "session_9999.json").write_text(
            json.dumps(
                {
                    "session_id": "upy-mock-1",
                    "pid": 9999,
                    "host": "127.0.0.1",
                    "port": self.port,
                    "token": _MockBridgeHandler.expected_token,
                    "project": "SilverGame",
                    "build_target": "Editor",
                    "platform": "Win64",
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def test_discovery_permissions_and_disconnect_cache(self) -> None:
        mgr = SessionManager(saved_dir=self.saved_dir, permission_mode="readonly")
        sessions = mgr.refresh_sessions()
        self.assertEqual(len(sessions), 1)
        self.assertTrue(sessions[0].online)

        with self.assertRaises(DebugBridgeError):
            mgr.check_permission("debug", "python_eval")

        logs = mgr.call_rpc("log.query", {"since_seq": 0})
        self.assertEqual(logs["count"], 1)

        # Simulate game crash / server shutdown; cached logs must remain readable.
        self.httpd.shutdown()
        cached = mgr.call_rpc("log.query", {"since_seq": 0})
        self.assertTrue(cached.get("cached_after_disconnect"))
        self.assertEqual(cached["count"], 1)

    def test_fastmcp_registers_all_21_tools(self) -> None:
        mcp, _mgr = create_server(saved_dir=self.saved_dir, permission_mode="full")
        tools = asyncio.run(mcp.list_tools())
        names = {t.name for t in tools}
        expected = {
            "runtime_list_sessions",
            "runtime_connect_remote",
            "runtime_get_status",
            "runtime_control",
            "log_query",
            "python_get_exceptions",
            "python_reload",
            "python_eval",
            "python_exec",
            "console_exec",
            "world_query_actors",
            "actor_inspect",
            "ui_inspect_widgets",
            "viewport_capture",
            "input_simulate",
            "python_inspect_object",
            "python_list_modules",
            "python_inspect_memory",
            "python_trace_function",
            "python_soft_breakpoint",
            "python_profile_capture",
        }
        self.assertTrue(expected.issubset(names), f"Missing tools: {expected - names}")


if __name__ == "__main__":
    unittest.main()
