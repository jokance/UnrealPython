"""Multi-process (non-Run-Under-One-Process) multi-instance UE 5.9 + MCP stdio E2E test.

Usage:
    python run_debug_mcp_multi_instance_test.py --editor <UnrealEditor-Cmd.exe> --project <Project.uproject>

Launches TWO independent UE 5.9 processes concurrently:
  1. Editor Dedicated Server (`-server -nullrhi -DisablePython -UPyDebug`)
  2. Editor Game Client (`-game -nullrhi -DisablePython -UPyDebug`)

Connects a single external `unreal_python_mcp` server over real MCP stdio and verifies:
  - Simultaneous auto-discovery of both independent PIDs / ports / tokens (`runtime_list_sessions`)
  - Distinct NetMode & build_target routing (`DedicatedServer` vs `Standalone`)
  - Complete Python 3.14 VM state isolation across both instances (`python_exec` / `python_eval`)
  - Log and exception isolation (`log_query` / `python_get_exceptions`)
  - Crash/termination resilience: terminating the server process retains cached logs/exceptions
    (`cached_after_disconnect == True`) while the client instance remains completely unaffected.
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

ROLE_TAG = "UNSET"

def on_init():
    ue.Log("UPY_MCP_MULTI_INIT")

def on_tick():
    pass

def on_shutdown():
    ue.Log("UPY_MCP_MULTI_SHUTDOWN")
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


async def _wait_for_both_sessions(
    session: ClientSession,
    server_pid: int,
    client_pid: int,
    timeout_sec: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    deadline = time.time() + timeout_sec
    srv_item: dict[str, Any] | None = None
    cli_item: dict[str, Any] | None = None
    while time.time() < deadline:
        data = await _call_tool(session, "runtime_list_sessions")
        if data.get("ok"):
            for item in data.get("sessions", []):
                if not item.get("online"):
                    continue
                pid = int(item.get("pid") or 0)
                if pid == server_pid:
                    srv_item = item
                elif pid == client_pid:
                    cli_item = item
            if srv_item is not None and cli_item is not None:
                return srv_item, cli_item
        await asyncio.sleep(0.5)
    raise TimeoutError(
        f"Timed out waiting for both instances (server_pid={server_pid} found={srv_item is not None}, "
        f"client_pid={client_pid} found={cli_item is not None})."
    )


async def _run_multi_checks(
    saved_debug_dir: Path,
    proc_server: subprocess.Popen[Any],
    proc_client: subprocess.Popen[Any],
    timeout_sec: float,
) -> None:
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

            # 1. Discover both independent OS processes concurrently
            srv_sess, cli_sess = await _wait_for_both_sessions(mcp_session, proc_server.pid, proc_client.pid, timeout_sec)
            sid_srv = srv_sess["session_id"]
            sid_cli = cli_sess["session_id"]
            _assert(sid_srv != sid_cli, "Server and client must have distinct session_id values.")
            _assert(srv_sess["port"] != cli_sess["port"], "Server and client must bind distinct TCP ports.")
            print(
                f"[PASS] runtime_list_sessions: discovered BOTH concurrent processes: "
                f"server={sid_srv} (pid={srv_sess['pid']}, port={srv_sess['port']}, target={srv_sess['build_target']}), "
                f"client={sid_cli} (pid={cli_sess['pid']}, port={cli_sess['port']}, target={cli_sess['build_target']})"
            )

            # 2. Verify distinct NetMode & active worlds
            st_srv = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid_srv})
            st_cli = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid_cli})
            _assert(st_srv["ok"] and any(w.get("net_mode") == "DedicatedServer" for w in st_srv["worlds"]), f"Expected DedicatedServer world: {st_srv}")
            _assert(st_cli["ok"] and len(st_cli["worlds"]) >= 1, f"Expected active Client/Game world: {st_cli}")
            print(
                f"[PASS] runtime_get_status: server_net_mode={st_srv['worlds'][0]['net_mode']}, "
                f"client_net_mode={st_cli['worlds'][0]['net_mode']}"
            )

            # 3. Verify complete Python 3.14 VM state isolation across instances
            ex_srv = await _call_tool(
                mcp_session,
                "python_exec",
                {"code": "import ue, ue_site\nue_site.ROLE_TAG = 'SERVER_ONLY_42'\nue.Log('SERVER_PING_LOG')", "session_id": sid_srv},
            )
            ex_cli = await _call_tool(
                mcp_session,
                "python_exec",
                {"code": "import ue, ue_site\nue_site.ROLE_TAG = 'CLIENT_ONLY_99'\nue.Log('CLIENT_PING_LOG')", "session_id": sid_cli},
            )
            _assert(ex_srv["ok"] and ex_srv["succeeded"], f"Server python_exec failed: {ex_srv}")
            _assert(ex_cli["ok"] and ex_cli["succeeded"], f"Client python_exec failed: {ex_cli}")

            ev_srv = await _call_tool(mcp_session, "python_eval", {"expression": "__import__('ue_site').ROLE_TAG", "session_id": sid_srv})
            ev_cli = await _call_tool(mcp_session, "python_eval", {"expression": "__import__('ue_site').ROLE_TAG", "session_id": sid_cli})
            _assert(ev_srv["ok"] and ev_srv["value"] == "SERVER_ONLY_42", f"Server VM state corrupted: {ev_srv}")
            _assert(ev_cli["ok"] and ev_cli["value"] == "CLIENT_ONLY_99", f"Client VM state corrupted: {ev_cli}")
            print("[PASS] Python 3.14 VM isolation verified: server='SERVER_ONLY_42', client='CLIENT_ONLY_99'")

            # 4. Verify log & exception isolation
            logs_srv = await _call_tool(mcp_session, "log_query", {"contains": "PING_LOG", "session_id": sid_srv})
            logs_cli = await _call_tool(mcp_session, "log_query", {"contains": "PING_LOG", "session_id": sid_cli})
            srv_msgs = [e["message"] for e in logs_srv.get("entries", [])]
            cli_msgs = [e["message"] for e in logs_cli.get("entries", [])]
            _assert(any("SERVER_PING_LOG" in m for m in srv_msgs) and not any("CLIENT_PING_LOG" in m for m in srv_msgs), f"Server log isolation failed: {srv_msgs}")
            _assert(any("CLIENT_PING_LOG" in m for m in cli_msgs) and not any("SERVER_PING_LOG" in m for m in cli_msgs), f"Client log isolation failed: {cli_msgs}")

            await _call_tool(mcp_session, "python_exec", {"code": "raise ValueError('server_only_boom')", "session_id": sid_srv})
            exc_srv = await _call_tool(mcp_session, "python_get_exceptions", {"limit": 10, "session_id": sid_srv})
            exc_cli = await _call_tool(mcp_session, "python_get_exceptions", {"limit": 10, "session_id": sid_cli})
            _assert(exc_srv["ok"] and any("server_only_boom" in e.get("message", "") for e in exc_srv["exceptions"]), f"Server exception missing: {exc_srv}")
            _assert(exc_cli["ok"] and not any("server_only_boom" in e.get("message", "") for e in exc_cli["exceptions"]), f"Client saw server exception: {exc_cli}")
            print("[PASS] Log & exception isolation verified across DedicatedServer and Game Client")

            # 4b. Verify net_inspect_replication & net_diff_actor across DedicatedServer and Client
            net_srv = await _call_tool(mcp_session, "net_inspect_replication", {"session_id": sid_srv})
            net_cli = await _call_tool(mcp_session, "net_inspect_replication", {"session_id": sid_cli})
            _assert(net_srv["ok"] and net_srv["net_mode"] == "DedicatedServer" and net_srv["total_replicated_actors"] >= 1, f"Server net_inspect_replication failed: {net_srv}")
            _assert(net_cli["ok"], f"Client net_inspect_replication failed: {net_cli}")

            srv_actor_names = {a["name"] for a in net_srv.get("replicated_actors", [])}
            cli_actor_names = {a["name"] for a in net_cli.get("replicated_actors", [])}
            common_names = sorted(srv_actor_names & cli_actor_names)
            _assert(bool(common_names), f"No common replicated actor name across server={srv_actor_names} client={cli_actor_names}")
            shared_actor = common_names[0]

            set_srv = await _call_tool(
                mcp_session,
                "actor_set_property",
                {"actor": shared_actor, "property": "CustomTimeDilation", "value": "1.5", "session_id": sid_srv},
            )
            _assert(set_srv["ok"], f"Server actor_set_property failed on {shared_actor}: {set_srv}")
            diff = await _call_tool(
                mcp_session,
                "net_diff_actor",
                {"actor": shared_actor, "session_a": sid_srv, "session_b": sid_cli, "property_filter": "CustomTimeDilation"},
            )
            _assert(diff["ok"] and not diff["in_sync"] and "CustomTimeDilation" in diff["changed_properties"], f"net_diff_actor failed: {diff}")
            print(f"[PASS] net_inspect_replication & net_diff_actor ({shared_actor}): detected desync ({diff['changed_properties']['CustomTimeDilation']})")

            # 5. Force-terminate DedicatedServer to simulate crash: verify cached telemetry + zero impact on Client
            proc_server.terminate()
            proc_server.wait(timeout=15.0)
            await asyncio.sleep(0.4)

            cached_logs = await _call_tool(mcp_session, "log_query", {"contains": "SERVER_PING_LOG", "session_id": sid_srv})
            _assert(cached_logs["ok"] and cached_logs.get("cached_after_disconnect") is True and cached_logs["count"] >= 1, f"Expected cached server logs after crash: {cached_logs}")
            cached_excs = await _call_tool(mcp_session, "python_get_exceptions", {"limit": 10, "session_id": sid_srv})
            _assert(cached_excs["ok"] and cached_excs.get("cached_after_disconnect") is True and cached_excs["count"] >= 1, f"Expected cached server exceptions after crash: {cached_excs}")

            # Client must still be fully healthy and responsive
            cli_still_alive = await _call_tool(mcp_session, "python_eval", {"expression": "__import__('ue_site').ROLE_TAG", "session_id": sid_cli})
            _assert(cli_still_alive["ok"] and cli_still_alive["value"] == "CLIENT_ONLY_99", f"Client impacted by server crash: {cli_still_alive}")
            print("[PASS] Crash resilience verified: terminated server retained cached logs/exceptions while client stayed online & isolated")

            # 6. Cleanly exit Client
            await _call_tool(mcp_session, "console_exec", {"command": "Exit", "session_id": sid_cli})
            print("UPY_MCP_MULTI_INSTANCE_E2E_PASS")


def main() -> int:
    parser = argparse.ArgumentParser(description="Multi-process multi-instance UE 5.9 + MCP stdio E2E test.")
    parser.add_argument("--editor", required=True, help="Path to UnrealEditor-Cmd.exe")
    parser.add_argument("--project", required=True, help="Path to .uproject file")
    parser.add_argument("--timeout", type=float, default=180.0, help="Startup timeout in seconds")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    project_root = project.parent
    work_dir = project_root / "Saved" / "UnrealPythonDebugMultiTest"
    script_dir = work_dir / "Scripts"
    script_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "ue_site.py").write_text(_UE_SITE_CODE, encoding="utf-8")

    saved_debug_dir = project_root / "Saved" / "UnrealPythonDebug"
    rel_scripts = script_dir.relative_to(project_root).as_posix()

    common_args = [
        args.editor,
        str(project),
        "-nullrhi",
        "-DisablePython",
        "-UPyDebug",
        "-unattended",
        "-nosplash",
        "-nosound",
        f"-ini:Game:[UnrealPython]:ScriptPath={rel_scripts}",
    ]

    cmd_server = [*common_args, "-server", f"-abslog={work_dir / 'server.log'}"]
    cmd_client = [*common_args, "-game", f"-abslog={work_dir / 'client.log'}"]

    proc_server = subprocess.Popen(cmd_server)
    proc_client = subprocess.Popen(cmd_client)
    try:
        asyncio.run(_run_multi_checks(saved_debug_dir, proc_server, proc_client, args.timeout))
        return 0
    finally:
        for proc in (proc_server, proc_client):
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
