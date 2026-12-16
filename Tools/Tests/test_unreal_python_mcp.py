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

    def test_watch_attr_and_insights_trace(self) -> None:
        class _PlayerState:
            def __init__(self) -> None:
                self.hp = 100
                self.mp = 50

        mod = types.ModuleType("_upy_test_watch_mod")
        mod.player = _PlayerState()  # type: ignore[attr-defined]
        mod.GLOBAL_GOLD = 10  # type: ignore[attr-defined]

        class _BattleSim:
            def step(self, v: int) -> int:
                return v * 2

        _BattleSim.__module__ = "_upy_test_watch_mod"
        mod.BattleSim = _BattleSim  # type: ignore[attr-defined]
        sim = _BattleSim()

        def tick_logic(x: int) -> int:
            return x + 1

        tick_logic.__module__ = "_upy_test_watch_mod"
        mod.tick_logic = tick_logic  # type: ignore[attr-defined]
        sys.modules["_upy_test_watch_mod"] = mod

        insights_log: list[tuple[str, Any]] = []
        orig_begin = ue_debug_agent._cpp_insights_begin
        orig_end = ue_debug_agent._cpp_insights_end
        ue_debug_agent._cpp_insights_begin = lambda name, f="", line=0: insights_log.append(("begin", name))
        ue_debug_agent._cpp_insights_end = lambda: insights_log.append(("end", None))
        try:
            w1 = _call_agent("python.watch_attr", {"action": "add", "target": "_upy_test_watch_mod.player", "attr": "hp"})
            self.assertTrue(w1["ok"])
            w2 = _call_agent("python.watch_attr", {"action": "add", "target": "_upy_test_watch_mod", "attr": "GLOBAL_GOLD"})
            self.assertTrue(w2["ok"])

            mod.player.hp = 75
            mod.player.mp = 20  # not watched
            mod.GLOBAL_GOLD = 999

            evts = _call_agent("python.watch_attr", {"action": "get_events"})
            self.assertTrue(evts["ok"])
            self.assertEqual(evts["result"]["count"], 2)
            self.assertEqual(evts["result"]["events"][0]["old_value"], "100")
            self.assertEqual(evts["result"]["events"][0]["new_value"], "75")
            self.assertEqual(evts["result"]["events"][1]["attr"], "GLOBAL_GOLD")
            self.assertEqual(evts["result"]["events"][1]["new_value"], "999")
            _call_agent("python.watch_attr", {"action": "clear"})

            # Module-level batch trace (must attach both tick_logic and BattleSim.step)
            tr = _call_agent(
                "python.trace_function",
                {"action": "add", "target": "_upy_test_watch_mod", "emit_insights": True},
            )
            self.assertTrue(tr["ok"] and tr["result"]["count"] >= 2)
            self.assertEqual(tick_logic(41), 42)
            self.assertEqual(sim.step(10), 20)
            self.assertIn(("begin", "Py:_upy_test_watch_mod.tick_logic"), insights_log)
            self.assertIn(("begin", "Py:_upy_test_watch_mod.BattleSim.step"), insights_log)
            _call_agent("python.trace_function", {"action": "clear"})

            # Global project-script Insights capture
            insights_log.clear()
            gi = _call_agent("python.insights_capture", {"action": "start", "duration_sec": 5.0})
            self.assertTrue(gi["ok"] and gi["result"]["active"])
            self.assertEqual(tick_logic(5), 6)
            gi_stop = _call_agent("python.insights_capture", {"action": "stop"})
            self.assertTrue(gi_stop["ok"] and not gi_stop["result"]["active"])
            self.assertGreaterEqual(gi_stop["result"]["scopes_emitted"], 1)
            self.assertEqual(
                sum(1 for kind, _n in insights_log if kind == "begin"),
                sum(1 for kind, _n in insights_log if kind == "end"),
            )
        finally:
            ue_debug_agent._cpp_insights_begin = orig_begin
            ue_debug_agent._cpp_insights_end = orig_end
            sys.modules.pop("_upy_test_watch_mod", None)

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
        if method == "actor.inspect":
            self._send_json(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "location": {"x": 10.0, "y": 20.0, "z": 30.0},
                        "hidden": False,
                        "tags": ["Hero"],
                        "properties": {"Health": "100"},
                    },
                },
            )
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

        # Orphan dead PID discovery file must be auto-cleaned on refresh_sessions().
        orphan_file = self.saved_dir / "session_99999999.json"
        orphan_file.write_text(
            json.dumps(
                {
                    "session_id": "upy-dead-orphan",
                    "pid": 99999999,
                    "host": "127.0.0.1",
                    "port": 1,
                    "token": "dead",
                }
            ),
            encoding="utf-8",
        )
        mgr.refresh_sessions()
        self.assertFalse(orphan_file.exists(), "Orphan dead-PID session file should be automatically deleted.")

        # Test wait_for(log_contains) and diff_actor against mock server.
        wf = mgr.wait_for(kind="log_contains", target="boot ok", timeout_sec=1.0)
        self.assertTrue(wf["matched"])
        diff = mgr.diff_actor(actor="HeroActor", session_a="upy-mock-1", session_b="upy-mock-1")
        self.assertTrue(diff["in_sync"])

        # Simulate game crash / server shutdown; cached logs must remain readable.
        self.httpd.shutdown()
        cached = mgr.call_rpc("log.query", {"since_seq": 0})
        self.assertTrue(cached.get("cached_after_disconnect"))
        self.assertEqual(cached["count"], 1)

    def test_fastmcp_registers_all_28_tools_resources_and_prompts(self) -> None:
        mcp, _mgr = create_server(saved_dir=self.saved_dir, permission_mode="full")
        tools = asyncio.run(mcp.list_tools())
        names = {t.name for t in tools}
        expected = {
            "runtime_list_sessions",
            "runtime_connect_remote",
            "runtime_get_status",
            "runtime_control",
            "runtime_wait_for",
            "log_query",
            "python_get_exceptions",
            "python_reload",
            "python_eval",
            "python_exec",
            "console_exec",
            "world_query_actors",
            "actor_inspect",
            "actor_set_property",
            "actor_teleport",
            "ui_inspect_widgets",
            "ui_set_text",
            "viewport_capture",
            "input_simulate",
            "net_inspect_replication",
            "net_diff_actor",
            "python_inspect_object",
            "python_list_modules",
            "python_inspect_memory",
            "python_trace_function",
            "python_insights_capture",
            "python_watch_attr",
            "python_soft_breakpoint",
            "python_profile_capture",
        }
        self.assertEqual(len(expected), 29)
        self.assertTrue(expected.issubset(names), f"Missing tools: {expected - names}")

        resources = asyncio.run(mcp.list_resources())
        res_uris = {str(r.uri) for r in resources}
        self.assertTrue({"ue://sessions", "ue://status", "ue://logs/recent", "ue://exceptions/recent"}.issubset(res_uris))

        prompts = asyncio.run(mcp.list_prompts())
        prompt_names = {p.name for p in prompts}
        self.assertTrue(
            {"diagnose_recent_errors", "hot_reload_and_verify", "profile_frame_spikes", "debug_multiplayer_desync"}.issubset(prompt_names)
        )


if __name__ == "__main__":
    unittest.main()
