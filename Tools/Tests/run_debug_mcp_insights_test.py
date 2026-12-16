"""End-to-end Unreal Insights `.utrace` verification for `python_trace_function(emit_insights=True)`.

Usage:
    python run_debug_mcp_insights_test.py --editor <UnrealEditor-Cmd.exe> --insights <UnrealInsights.exe> --project <Project.uproject>

1. Launches UE 5.9 with `-trace=cpu,frame -tracefile=<Saved/UnrealPythonDebugInsightsTest/upy_insights.utrace>`.
2. Connects via real MCP stdio and enables `python_trace_function(..., emit_insights=True)` on `insights_helper.heavy_gameplay_tick`.
3. Lets ~2 seconds of heavy Python ticks record into the `.utrace` stream, then cleanly exits UE.
4. Runs `UnrealInsights.exe -OpenTraceFile=<utrace> -NoUI -AutoQuit -ExecOnAnalysisCompleteCmd="TimingInsights.ExportTimers <timers.csv>"`
   and asserts that `Py:insights_helper.heavy_gameplay_tick` is present in the Unreal Insights Timers table with real CPU samples.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
MCP_DIR = PLUGIN_ROOT / "Tools" / "UnrealPythonMCP"

_HELPER_CODE = """\
class BattleSim:
    def step(self, tick_idx: int) -> int:
        acc = 0
        for i in range(15000):
            acc += (i ^ tick_idx) & 63
        return acc

def heavy_gameplay_tick(tick_idx: int) -> int:
    total = 0
    for i in range(30000):
        total += (i * tick_idx) & 255
    return total
"""

_AUTO_MOD_CODE = """\
def nested_child(val: int) -> int:
    total = 0
    for i in range(12000):
        total += (i + val) & 127
    return total

def outer_auto_step(tick_idx: int) -> int:
    return nested_child(tick_idx)
"""

_UE_SITE_CODE = """\
import ue
import insights_helper
import insights_auto_mod

TICK_IDX = 0
LAST_VAL = 0
SIM = insights_helper.BattleSim()

def on_init():
    ue.Log("UPY_MCP_INSIGHTS_INIT")

def on_tick():
    global TICK_IDX, LAST_VAL
    TICK_IDX += 1
    LAST_VAL = insights_helper.heavy_gameplay_tick(TICK_IDX) + SIM.step(TICK_IDX) + insights_auto_mod.outer_auto_step(TICK_IDX)

def on_shutdown():
    ue.Log("UPY_MCP_INSIGHTS_SHUTDOWN")
"""


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


async def _call_tool(session: ClientSession, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    res = await session.call_tool(name, arguments or {})
    _assert(res.content and len(res.content) > 0, f"Tool '{name}' returned empty content.")
    text = getattr(res.content[0], "text", "")
    _assert(bool(text), f"Tool '{name}' returned non-text content: {res.content}")
    return json.loads(text)


async def _wait_for_session(session: ClientSession, target_pid: int, timeout_sec: float) -> str:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        data = await _call_tool(session, "runtime_list_sessions")
        if data.get("ok"):
            for item in data.get("sessions", []):
                if item.get("online") and int(item.get("pid") or 0) == target_pid:
                    return str(item["session_id"])
        await asyncio.sleep(0.4)
    raise TimeoutError(f"UE session (pid={target_pid}) did not come online within {timeout_sec}s.")


async def _run_capture(saved_debug_dir: Path, target_pid: int, timeout_sec: float) -> None:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{MCP_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(MCP_DIR)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "unreal_python_mcp", "--mode", "full", "--saved-dir", str(saved_debug_dir)],
        env=env,
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as mcp_session:
            await mcp_session.initialize()
            sid = await _wait_for_session(mcp_session, target_pid, timeout_sec)
            print(f"[PASS] Discovered live UE session: {sid} (pid={target_pid})")

            # Mode A: Module-level batch trace (attaches both heavy_gameplay_tick AND BattleSim.step)
            tr = await _call_tool(
                mcp_session,
                "python_trace_function",
                {
                    "action": "add",
                    "target": "insights_helper",
                    "emit_insights": True,
                    "session_id": sid,
                },
            )
            _assert(
                tr["ok"] and tr["count"] >= 2 and tr["trace"]["insights_available"] is True,
                f"Failed to enable module batch Unreal Insights trace: {tr}",
            )
            print(f"[PASS] Mode A module batch trace enabled on insights_helper ({tr['count']} functions/methods)")

            await asyncio.sleep(1.0)
            ev = await _call_tool(mcp_session, "python_trace_function", {"action": "get_events", "limit": 50, "session_id": sid})
            _assert(ev["ok"] and ev["count"] >= 4, f"Expected live trace events: {ev}")
            await _call_tool(mcp_session, "python_trace_function", {"action": "clear", "session_id": sid})
            print(f"[PASS] Mode A captured {ev['count']} live trace events")

            # Mode B: Global project-script Insights capture (automatically captures unspecified insights_auto_mod.outer_auto_step & nested_child!)
            gi_start = await _call_tool(
                mcp_session,
                "python_insights_capture",
                {"action": "start", "duration_sec": 3.0, "session_id": sid},
            )
            _assert(gi_start["ok"] and gi_start["active"] is True, f"Global insights start failed: {gi_start}")
            await asyncio.sleep(1.0)
            gi_stop = await _call_tool(mcp_session, "python_insights_capture", {"action": "stop", "session_id": sid})
            _assert(
                gi_stop["ok"] and not gi_stop["active"] and gi_stop["scopes_emitted"] >= 10,
                f"Global insights stop failed: {gi_stop}",
            )
            print(
                f"[PASS] Mode B global project-script Insights capture: "
                f"scopes_emitted={gi_stop['scopes_emitted']}, unique={gi_stop['unique_functions_count']}"
            )

            await _call_tool(mcp_session, "console_exec", {"command": "Exit", "session_id": sid})


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify real .utrace Unreal Insights output from UnrealPythonDebug.")
    parser.add_argument("--editor", required=True, help="Path to UnrealEditor-Cmd.exe")
    parser.add_argument("--insights", required=True, help="Path to UnrealInsights.exe")
    parser.add_argument("--project", required=True, help="Path to .uproject file")
    parser.add_argument("--timeout", type=float, default=180.0, help="Startup timeout in seconds")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    project_root = project.parent
    work_dir = project_root / "Saved" / "UnrealPythonDebugInsightsTest"
    script_dir = work_dir / "Scripts"
    script_dir.mkdir(parents=True, exist_ok=True)

    (script_dir / "insights_helper.py").write_text(_HELPER_CODE, encoding="utf-8")
    (script_dir / "insights_auto_mod.py").write_text(_AUTO_MOD_CODE, encoding="utf-8")
    (script_dir / "ue_site.py").write_text(_UE_SITE_CODE, encoding="utf-8")

    utrace_path = work_dir / "upy_insights.utrace"
    timers_csv = work_dir / "timers.csv"
    utrace_path.unlink(missing_ok=True)
    timers_csv.unlink(missing_ok=True)

    saved_debug_dir = project_root / "Saved" / "UnrealPythonDebug"

    cmd = [
        args.editor,
        str(project),
        "-game",
        "-nullrhi",
        "-DisablePython",
        "-UPyDebug",
        "-trace=cpu,frame",
        f"-tracefile={utrace_path}",
        "-unattended",
        "-nosplash",
        "-nosound",
        f"-ini:Game:[UnrealPython]:ScriptPath={script_dir.relative_to(project_root).as_posix()}",
        f"-abslog={work_dir / 'engine.log'}",
    ]

    proc = subprocess.Popen(cmd)
    try:
        asyncio.run(_run_capture(saved_debug_dir, proc.pid, args.timeout))
        proc.wait(timeout=30.0)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    _assert(utrace_path.is_file() and utrace_path.stat().st_size > 1024, f"Missing or empty .utrace file: {utrace_path}")
    print(f"[PASS] Recorded .utrace file: {utrace_path} ({utrace_path.stat().st_size:,} bytes)")

    # Export Timers table using UnrealInsights CLI to prove the dynamic event landed in the trace!
    # UE's FParse::Value expects quotes after '=' rather than wrapping the entire flag token.
    export_cmdline = (
        f'"{args.insights}" '
        f'-OpenTraceFile="{utrace_path}" '
        f'-AutoQuit '
        f'-ABSLOG="{work_dir / "insights_export.log"}" '
        f'-ExecOnAnalysisCompleteCmd="TimingInsights.ExportTimers {timers_csv}"'
    )
    exp_proc = subprocess.run(export_cmdline, timeout=90, check=False)
    _assert(exp_proc.returncode == 0, f"UnrealInsights export failed with code {exp_proc.returncode}")
    _assert(timers_csv.is_file(), f"Timers CSV not created: {timers_csv}")

    matched_rows: list[dict[str, str]] = []
    matched_names: set[str] = set()
    with timers_csv.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = (row.get("Name") or row.get("Timer") or "").strip()
            if name.startswith("Py:") or "UPyDebugPythonTools_" in name:
                matched_rows.append(row)
                matched_names.add(name)

    required_timers = [
        "Py:insights_helper.heavy_gameplay_tick",
        "Py:insights_helper.BattleSim.step",
        "Py:insights_auto_mod.outer_auto_step",
        "Py:insights_auto_mod.nested_child",
    ]
    for req in required_timers:
        _assert(req in matched_names, f"Required timer '{req}' not found in Unreal Insights CSV! Found: {sorted(matched_names)}")
    print(f"[PASS] UnrealInsights CLI verified {len(matched_rows)} matching CPU trace timer(s):")
    for r in matched_rows:
        print("      ", dict(r))
    print("UPY_MCP_INSIGHTS_TRACE_PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
