"""End-to-end UE 5.9 Editor PIE test for UnrealPythonDebug + UnrealPythonMCP (`start_pie` / `stop_pie`).

Usage:
    python run_debug_mcp_editor_pie_test.py --editor <UnrealEditor.exe> --project <Project.uproject>

Launches a real Unreal Editor process (without `-game`), connects through the real MCP stdio server,
verifies `build_target == "Editor"`, calls `runtime_control(action="start_pie")`, waits for the live
PIE world to start, verifies PIE-scoped inspection (`world_query_actors`, `python_eval`, `viewport_capture`,
`pause`/`resume`), then calls `runtime_control(action="stop_pie")` and verifies the PIE world cleanly ends
while the Editor debug bridge stays online.
"""

from __future__ import annotations

import argparse
import asyncio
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

_UE_SITE_CODE = """\
import ue

def on_init():
    ue.Log("UPY_MCP_EDITOR_PIE_TEST_INIT")

def on_tick():
    pass

def on_shutdown():
    ue.Log("UPY_MCP_EDITOR_PIE_TEST_SHUTDOWN")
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


async def _wait_for_editor_session(session: ClientSession, target_pid: int, timeout_sec: float) -> dict[str, Any]:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        data = await _call_tool(session, "runtime_list_sessions")
        if data.get("ok"):
            for item in data.get("sessions", []):
                if item.get("online") and int(item.get("pid") or 0) == target_pid:
                    return item
        await asyncio.sleep(0.5)
    raise TimeoutError(f"Editor session (pid={target_pid}) did not come online within {timeout_sec}s.")


async def _wait_for_pie_state(
    session: ClientSession,
    sid: str,
    expect_pie: bool,
    timeout_sec: float = 45.0,
) -> dict[str, Any]:
    deadline = time.time() + timeout_sec
    last_status: dict[str, Any] = {}
    while time.time() < deadline:
        last_status = await _call_tool(session, "runtime_get_status", {"session_id": sid})
        if last_status.get("ok"):
            pie_worlds = [w for w in last_status.get("worlds", []) if w.get("world_type") == "PIE"]
            if expect_pie and pie_worlds:
                return pie_worlds[0]
            if not expect_pie and not pie_worlds:
                return last_status
        await asyncio.sleep(0.4)
    raise TimeoutError(
        f"Timed out waiting for expect_pie={expect_pie}. Last status: {json.dumps(last_status, ensure_ascii=False)}"
    )


async def _run_pie_checks(saved_debug_dir: Path, target_pid: int, timeout_sec: float) -> None:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{MCP_DIR}{os.pathsep}{existing_pp}" if existing_pp else str(MCP_DIR)

    server_params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "unreal_python_mcp",
            "--mode",
            "full",
            "--saved-dir",
            str(saved_debug_dir),
        ],
        env=env,
    )

    async with stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as mcp_session:
            await mcp_session.initialize()

            # 1. Discover real Editor session
            discovered = await _wait_for_editor_session(mcp_session, target_pid, timeout_sec)
            sid = discovered["session_id"]
            _assert(discovered["build_target"] == "Editor", f"Expected build_target='Editor', got: {discovered}")
            print(f"[PASS] Discovered live UE Editor session: {sid} (build_target={discovered['build_target']}, port={discovered['port']})")

            # Wait briefly for Editor main frame & world to finish opening
            pre_status: dict[str, Any] = {}
            for _ in range(40):
                pre_status = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid})
                if pre_status.get("ok") and any(w.get("world_type") == "Editor" for w in pre_status.get("worlds", [])):
                    break
                await asyncio.sleep(0.5)
            editor_worlds = [w for w in pre_status.get("worlds", []) if w.get("world_type") == "Editor"]
            pie_before = [w for w in pre_status.get("worlds", []) if w.get("world_type") == "PIE"]
            _assert(len(editor_worlds) >= 1, f"Expected Editor world before PIE: {pre_status}")
            _assert(len(pie_before) == 0, f"Unexpected PIE world already active: {pre_status}")
            print(f"[PASS] Pre-PIE Editor state verified: editor_worlds={len(editor_worlds)}, map={editor_worlds[0]['map_name']}")

            # 2. Start PIE via MCP tool
            start_res = await _call_tool(mcp_session, "runtime_control", {"action": "start_pie", "session_id": sid})
            _assert(start_res["ok"] and start_res.get("requested") is True, f"start_pie failed: {start_res}")
            pie_world = await _wait_for_pie_state(mcp_session, sid, expect_pie=True, timeout_sec=60.0)
            pie_world_id = pie_world["world_id"]
            print(f"[PASS] runtime_control(start_pie): PIE world active (world_id={pie_world_id}, map={pie_world['map_name']}, net_mode={pie_world['net_mode']})")

            # 3. Verify default world resolution prefers PIE world + live PIE tools work
            actors = await _call_tool(mcp_session, "world_query_actors", {"limit": 10, "session_id": sid})
            _assert(actors["ok"] and actors["world_id"] == pie_world_id and actors["total_matched"] >= 1, f"PIE actor query failed: {actors}")
            print(f"[PASS] PIE default world routing verified: world_id={actors['world_id']}, actors={actors['total_matched']}")

            ev = await _call_tool(mcp_session, "python_eval", {"expression": "world.GetName()", "session_id": sid})
            _assert(ev["ok"] and ev["succeeded"] and ev["value"], f"PIE python_eval failed: {ev}")
            print(f"[PASS] PIE python_eval: world.GetName() == {ev['value']!r}")

            pause_res = await _call_tool(mcp_session, "runtime_control", {"action": "pause", "world_id": pie_world_id, "session_id": sid})
            _assert(pause_res["ok"] and pause_res["is_paused"] is True, f"PIE pause failed: {pause_res}")
            resume_res = await _call_tool(mcp_session, "runtime_control", {"action": "resume", "world_id": pie_world_id, "session_id": sid})
            _assert(resume_res["ok"] and resume_res["is_paused"] is False, f"PIE resume failed: {resume_res}")
            print("[PASS] PIE pause/resume verified")

            await asyncio.sleep(0.35)
            cap = await _call_tool(mcp_session, "viewport_capture", {"world_id": pie_world_id, "max_width": 640, "session_id": sid})
            _assert(cap["ok"] and Path(cap["file_path"]).is_file(), f"PIE viewport_capture failed: {cap}")
            print(f"[PASS] PIE viewport_capture: {cap['width']}x{cap['height']} ({cap['bytes']} bytes) -> {Path(cap['file_path']).name}")

            # 4. Stop PIE via MCP tool and verify clean return to Editor-only state
            stop_res = await _call_tool(mcp_session, "runtime_control", {"action": "stop_pie", "session_id": sid})
            _assert(stop_res["ok"] and stop_res.get("requested") is True, f"stop_pie failed: {stop_res}")
            post_status = await _wait_for_pie_state(mcp_session, sid, expect_pie=False, timeout_sec=30.0)
            _assert(any(w.get("world_type") == "Editor" for w in post_status.get("worlds", [])), f"Editor world missing after stop_pie: {post_status}")
            print("[PASS] runtime_control(stop_pie): PIE ended cleanly and Editor bridge remains online")

            # Cleanly exit Editor
            await _call_tool(mcp_session, "console_exec", {"command": "Exit", "session_id": sid})
            print("UPY_MCP_EDITOR_PIE_E2E_PASS")


def main() -> int:
    parser = argparse.ArgumentParser(description="UE 5.9 Editor PIE start_pie/stop_pie MCP E2E test.")
    parser.add_argument("--editor", required=True, help="Path to UnrealEditor.exe")
    parser.add_argument("--project", required=True, help="Path to .uproject file")
    parser.add_argument("--timeout", type=float, default=180.0, help="Editor startup timeout in seconds")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    project_root = project.parent
    work_dir = project_root / "Saved" / "UnrealPythonDebugEditorPieTest"
    script_dir = work_dir / "Scripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "ue_site.py").write_text(_UE_SITE_CODE, encoding="utf-8")

    saved_debug_dir = project_root / "Saved" / "UnrealPythonDebug"
    log_path = work_dir / "editor.log"

    cmd = [
        args.editor,
        str(project),
        "-DisablePython",
        "-UPyDebug",
        "-unattended",
        "-nosplash",
        "-nosound",
        f"-ini:Game:[UnrealPython]:ScriptPath={script_dir.relative_to(project_root).as_posix()}",
        f"-abslog={log_path}",
    ]

    proc = subprocess.Popen(cmd)
    try:
        asyncio.run(_run_pie_checks(saved_debug_dir, proc.pid, args.timeout))
        return 0
    finally:
        if proc.poll() is None:
            try:
                proc.wait(timeout=15.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()


if __name__ == "__main__":
    sys.exit(main())
