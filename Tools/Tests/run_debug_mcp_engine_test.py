"""End-to-end headless UE test for UnrealPythonDebug + UnrealPythonMCP (Phases 1, 2, 3).

Usage:
    python run_debug_mcp_engine_test.py --editor <UnrealEditor-Cmd.exe> --project <Project.uproject>

Launches a headless `-game -nullrhi -DisablePython` session with isolated test scripts under
`Saved/UnrealPythonDebugMcpTest/Scripts`, discovers the live UnrealPythonDebug bridge through
`SessionManager`, and verifies all 3 phases end-to-end against real UE + Python 3.14.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGIN_ROOT / "Tools" / "UnrealPythonMCP"))

from unreal_python_mcp.session_manager import DebugBridgeError, SessionManager  # noqa: E402

_TEST_HELPER_V1 = """\
VERSION = 1

def compute_score(x: int, bonus: int = 5) -> int:
    return x * 2 + bonus
"""

_TEST_HELPER_V2 = """\
VERSION = 2

def compute_score(x: int, bonus: int = 5) -> int:
    return x * 3 + bonus
"""

_TEST_UE_SITE = """\
import ue
import mcp_test_helper

TICK_COUNT = 0
LAST_SCORE = 0

def on_init():
    ue.Log("UPY_MCP_TEST_INIT")

def on_tick():
    global TICK_COUNT, LAST_SCORE
    TICK_COUNT += 1
    LAST_SCORE = mcp_test_helper.compute_score(TICK_COUNT)

def on_shutdown():
    ue.Log("UPY_MCP_TEST_SHUTDOWN")
"""


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _wait_for_session(manager: SessionManager, target_pid: int, timeout_sec: float) -> str:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        sessions = manager.refresh_sessions()
        for session in sessions:
            if session.online and session.pid == target_pid:
                return session.session_id
        time.sleep(0.5)
    raise TimeoutError(f"UnrealPythonDebug session for PID {target_pid} did not appear within {timeout_sec}s.")


def main() -> int:
    parser = argparse.ArgumentParser(description="End-to-end UE engine test for UnrealPythonDebug + MCP.")
    parser.add_argument("--editor", required=True, help="Path to UnrealEditor-Cmd.exe")
    parser.add_argument("--project", required=True, help="Path to .uproject file")
    parser.add_argument("--timeout", type=float, default=180.0, help="Startup timeout in seconds")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    project_root = project.parent
    work_dir = project_root / "Saved" / "UnrealPythonDebugMcpTest"
    script_dir = work_dir / "Scripts"
    script_dir.mkdir(parents=True, exist_ok=True)

    helper_path = script_dir / "mcp_test_helper.py"
    site_path = script_dir / "ue_site.py"
    helper_path.write_text(_TEST_HELPER_V1, encoding="utf-8")
    site_path.write_text(_TEST_UE_SITE, encoding="utf-8")

    saved_debug_dir = project_root / "Saved" / "UnrealPythonDebug"
    log_path = work_dir / "engine.log"

    cmd = [
        args.editor,
        str(project),
        "-game",
        "-nullrhi",
        "-DisablePython",
        "-UPyDebug",
        "-UPyDebugToken=",
        "-unattended",
        "-nosplash",
        "-nosound",
        f"-ini:Game:[UnrealPython]:ScriptPath={script_dir.relative_to(project_root).as_posix()}",
        f"-abslog={log_path}",
    ]

    proc = subprocess.Popen(cmd)
    manager = SessionManager(saved_dir=saved_debug_dir, permission_mode="full")
    try:
        sid = _wait_for_session(manager, proc.pid, args.timeout)
        print(f"[PASS] Discovered live UE session: {sid} (pid={proc.pid})")

        # BUG-52: empty -UPyDebugToken= must NOT disable auth; unauthenticated requests must get 401; token must not be logged
        session_sec = next(s for s in manager.refresh_sessions() if s.session_id == sid)
        _assert(len(session_sec.token) >= 32, f"Expected generated non-empty token despite empty -UPyDebugToken=, got {session_sec.token!r}")
        for url, payload, headers in [
            (f"http://{session_sec.host}:{session_sec.port}/health", None, {}),
            (f"http://{session_sec.host}:{session_sec.port}/rpc", b'{"jsonrpc":"2.0","id":1,"method":"runtime.status","params":{}}', {"Content-Type": "application/json"}),
            (f"http://{session_sec.host}:{session_sec.port}/health", None, {"Authorization": "Bearer wrong-token"}),
        ]:
            req = urllib.request.Request(url, data=payload, headers=headers)
            got_401 = False
            try:
                urllib.request.urlopen(req, timeout=5.0)
            except urllib.error.HTTPError as http_err:
                got_401 = http_err.code == 401
            _assert(got_401, f"Expected HTTP 401 for unauthenticated/invalid request to {url}")
        if log_path.is_file():
            log_text = log_path.read_text(encoding="utf-8", errors="ignore")
            _assert(f"token={session_sec.token}" not in log_text, "Auth token leaked into engine log without -UPyDebugLogToken")
        print("[PASS] BUG-52 auth token fail-closed, 401 enforcement, and no log token leak verified")

        # Phase 1: Status, Log, Eval, Exec, Exceptions, Hot Reload, Console
        status = manager.call_rpc("runtime.status", {}, session_id=sid)
        _assert(status["python_initialized"] is True, f"Python not initialized: {status}")
        _assert(len(status["worlds"]) >= 1, f"No active world: {status}")
        print(f"[PASS] Phase 1 runtime.status: worlds={len(status['worlds'])}, frame={status['frame_counter']}")

        logs = manager.call_rpc("log.query", {"contains": "UPY_MCP_TEST_INIT", "limit": 20}, session_id=sid)
        _assert(logs["count"] >= 1, f"Init log not found: {logs}")
        print(f"[PASS] Phase 1 log.query: matched={logs['count']}")

        ev = manager.call_rpc("python.eval", {"expression": "import sys; sys.version_info[:2]"}, session_id=sid)
        # Note: eval only accepts expressions, so test clean expression:
        ev = manager.call_rpc("python.eval", {"expression": "__import__('sys').version_info[:2]"}, session_id=sid)
        _assert(ev["succeeded"] and ev["value"][0] == 3 and ev["value"][1] == 14, f"Expected Python 3.14, got: {ev}")
        print(f"[PASS] Phase 1 python.eval inside live UE Python {ev['value']}")

        # Trigger structured exception and verify capture
        bad_ev = manager.call_rpc("python.eval", {"expression": "1 / 0"}, session_id=sid)
        _assert(not bad_ev["succeeded"] and bad_ev["exception"]["type"] == "ZeroDivisionError", f"Expected ZeroDivisionError: {bad_ev}")
        excs = manager.call_rpc("python.get_exceptions", {"since_seq": 0, "limit": 10}, session_id=sid)
        _assert(excs["count"] >= 1, f"No exceptions recorded: {excs}")
        print(f"[PASS] Phase 1 python.get_exceptions: count={excs['count']}")

        # Live Hot Reload test
        helper_path.write_text(_TEST_HELPER_V2, encoding="utf-8")
        reloaded = manager.call_rpc("python.reload", {"modules": ["mcp_test_helper"]}, session_id=sid)
        _assert(reloaded["succeeded"] and "mcp_test_helper" in reloaded["reloaded"], f"Hot reload failed: {reloaded}")
        v_check = manager.call_rpc("python.eval", {"expression": "__import__('mcp_test_helper').compute_score(10)"}, session_id=sid)
        _assert(v_check["succeeded"] and v_check["value"] == 35, f"Reloaded function mismatch: {v_check}")
        print(f"[PASS] Phase 1 python.reload: updated live function result={v_check['value']}")

        cvar_res = manager.call_rpc("console.exec", {"cvar": "t.MaxFPS"}, session_id=sid)
        _assert("value" in cvar_res, f"CVar query failed: {cvar_res}")
        print(f"[PASS] Phase 1 console.exec: t.MaxFPS={cvar_res['value']}")

        # Phase 2: World actors, Actor inspect, UI inspect, Control, Memory, Object inspect, Viewport headless error
        actors = manager.call_rpc("world.query_actors", {"limit": 10}, session_id=sid)
        _assert(actors["total_matched"] >= 1, f"Expected actors in world: {actors}")
        first_actor_path = actors["actors"][0]["path"]
        actor_detail = manager.call_rpc("actor.inspect", {"actor": first_actor_path, "max_properties": 10}, session_id=sid)
        _assert(actor_detail["path"] == first_actor_path, f"Actor inspect failed: {actor_detail}")
        print(f"[PASS] Phase 2 world.query_actors & actor.inspect: total={actors['total_matched']}, inspected={actor_detail['name']}")

        widgets = manager.call_rpc("ui.inspect_widgets", {"include_non_viewport": True}, session_id=sid)
        _assert("widgets" in widgets, f"UI inspect failed: {widgets}")
        print(f"[PASS] Phase 2 ui.inspect_widgets: root_count={widgets['root_widget_count']}")

        mem = manager.call_rpc("python.inspect_memory", {"sample_limit": 10}, session_id=sid)
        _assert("python_owned_uobject_count" in mem and "python_vm" in mem, f"Memory inspect failed: {mem}")
        print(f"[PASS] Phase 2 python.inspect_memory: owned={mem['python_owned_uobject_count']}, gc={mem['python_vm']['gc_counts']}")

        obj_insp = manager.call_rpc("python.inspect_object", {"target": "ue_site", "include_callables": True}, session_id=sid)
        _assert(obj_insp["handle"].startswith("pyh:"), f"Object inspect failed: {obj_insp}")
        print(f"[PASS] Phase 2 python.inspect_object: handle={obj_insp['handle']}")

        ctrl_td = manager.call_rpc("runtime.control", {"action": "set_time_dilation", "scale": 0.5}, session_id=sid)
        _assert(abs(ctrl_td["time_dilation"] - 0.5) < 0.01, f"Time dilation failed: {ctrl_td}")
        manager.call_rpc("runtime.control", {"action": "set_time_dilation", "scale": 1.0}, session_id=sid)
        print("[PASS] Phase 2 runtime.control: set_time_dilation verified")

        try:
            manager.call_rpc("viewport.capture", {}, session_id=sid)
            raise AssertionError("viewport.capture should return structured error under -nullrhi")
        except DebugBridgeError as exc:
            _assert(exc.code == -32014, f"Unexpected error code for nullrhi capture: {exc.code} {exc.message}")
            print(f"[PASS] Phase 2 viewport.capture headless guard: {exc.message}")

        # Phase 3: sys.monitoring function trace, conditional soft breakpoint, and runtime profiler
        trace_add = manager.call_rpc("python.trace_function", {"action": "add", "target": "mcp_test_helper.compute_score"}, session_id=sid)
        _assert(trace_add["trace"]["backend"] == "sys.monitoring", f"Expected sys.monitoring backend in Python 3.14: {trace_add}")
        time.sleep(0.25)
        trace_events = manager.call_rpc("python.trace_function", {"action": "get_events", "limit": 20}, session_id=sid)
        _assert(trace_events["count"] >= 2, f"Expected live trace events: {trace_events}")
        manager.call_rpc("python.trace_function", {"action": "clear"}, session_id=sid)
        print(f"[PASS] Phase 3 python.trace_function (sys.monitoring): captured {trace_events['count']} live events")

        bp_add = manager.call_rpc(
            "python.soft_breakpoint",
            {
                "action": "add",
                "target": "mcp_test_helper.compute_score",
                "condition": "x > 0",
                "pause_game": True,
                "hit_limit": 1,
            },
            session_id=sid,
        )
        _assert(bp_add["breakpoint"]["bp_id"].startswith("bp:"), f"BP add failed: {bp_add}")
        time.sleep(0.25)
        bp_hits = manager.call_rpc("python.soft_breakpoint", {"action": "get_hits"}, session_id=sid)
        _assert(bp_hits["count"] == 1, f"Expected 1 soft breakpoint hit: {bp_hits}")
        manager.call_rpc("python.soft_breakpoint", {"action": "clear"}, session_id=sid)
        manager.call_rpc("runtime.control", {"action": "resume"}, session_id=sid)
        print(f"[PASS] Phase 3 python.soft_breakpoint: hit captured with stack depth={len(bp_hits['hits'][0]['stack'])}")

        prof_start = manager.call_rpc("python.profile_capture", {"action": "start", "duration_sec": 2.0, "max_frames": 5}, session_id=sid)
        _assert(prof_start["active"] is True, f"Profiler start failed: {prof_start}")
        time.sleep(0.4)
        prof_report = manager.call_rpc("python.profile_capture", {"action": "stop", "top_n": 10}, session_id=sid)
        _assert(prof_report["frames_captured"] >= 1 and len(prof_report["hotspots"]) >= 1, f"Profiler report empty: {prof_report}")
        print(f"[PASS] Phase 3 python.profile_capture: frames={prof_report['frames_captured']}, hotspots={len(prof_report['hotspots'])}")

        # BUG-50a: stalled partial-body client must time out non-blockingly and NOT hang the server thread
        session_info = next(s for s in manager.refresh_sessions() if s.session_id == sid)
        stalled_sock = socket.create_connection((session_info.host, session_info.port), timeout=5.0)
        try:
            stalled_sock.sendall(
                (
                    f"POST /rpc HTTP/1.1\r\n"
                    f"Host: {session_info.host}:{session_info.port}\r\n"
                    f"Authorization: Bearer {session_info.token}\r\n"
                    f"Content-Length: 1024\r\n"
                    f"\r\n"
                    f"incomplete"
                ).encode("utf-8")
            )
            # Deliberately hold stalled_sock open without sending remaining body;
            # server must time out non-blockingly (~5s), close/reply 400, and immediately serve the next RPC.
            t0 = time.monotonic()
            stalled_sock.settimeout(8.0)
            stalled_resp = stalled_sock.recv(1024)
            elapsed = time.monotonic() - t0
            _assert(b"400" in stalled_resp or stalled_resp == b"", f"Unexpected stalled response: {stalled_resp!r}")
            manager.refresh_sessions()
            recovered = manager.call_rpc("runtime.status", {}, session_id=sid, timeout_sec=15.0)
            _assert(recovered["python_initialized"] is True, f"Server failed to recover after stalled client: {recovered}")
            _assert(elapsed < 8.0, f"Server took too long to recover from stalled client: {elapsed:.2f}s")
            print(f"[PASS] BUG-50a stalled client timed out cleanly without hanging server (recovered in {elapsed:.2f}s)")
        finally:
            stalled_sock.close()

        # BUG-50b: in-flight RPCs during engine Exit must NOT deadlock GameThread/WorkerThread
        stop_flood = threading.Event()
        def _rpc_flood() -> None:
            while not stop_flood.is_set():
                try:
                    manager.call_rpc("runtime.status", {}, session_id=sid, timeout_sec=30.0)
                except Exception:
                    break
        flood_thread = threading.Thread(target=_rpc_flood, daemon=True)
        flood_thread.start()
        time.sleep(0.05)

        # Request clean shutdown while flood_thread has an in-flight RPC
        t_exit = time.monotonic()
        manager.call_rpc("console.exec", {"command": "Exit"}, session_id=sid)
        rc = proc.wait(timeout=15.0)
        exit_elapsed = time.monotonic() - t_exit
        stop_flood.set()
        flood_thread.join(timeout=2.0)
        _assert(rc == 0, f"Engine exited with non-zero code {rc} during shutdown with in-flight RPC")
        print(f"[PASS] BUG-50b clean shutdown with in-flight RPC in {exit_elapsed:.2f}s (rc={rc})")

        print("UPY_MCP_E2E_PASS")
        return 0
    finally:
        if proc.poll() is None:
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    sys.exit(main())
