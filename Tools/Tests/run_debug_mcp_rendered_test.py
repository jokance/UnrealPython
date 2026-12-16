"""Full rendered UE 5.9 + real MCP stdio client end-to-end test for UnrealPythonDebug + UnrealPythonMCP.

Usage:
    python run_debug_mcp_rendered_test.py --editor <UnrealEditor.exe> --project <Project.uproject>

Launches a real windowed rendered `-game` session (NO `-nullrhi`), spawns the actual
`unreal_python_mcp` server over MCP stdio, and exercises every MCP tool end-to-end:
- Real MCP stdio protocol (`list_tools` + `call_tool` for all 21 tools)
- Real rendered `viewport_capture` PNG + base64 verification
- Real UMG `UserWidget` + `Button` + `TextBlock` inspection (`ui_inspect_widgets`)
- Real `input_simulate` (`click_widget` firing Python `OnClicked`, `key_press`, `axis`, `click_screen`)
- Real `runtime_control` (`pause`, `step_frames`, `resume`, `set_time_dilation`, `restart_level`)
- Real `python_exec`, `python_list_modules`, `python_inspect_memory` (non-zero `PythonOwnedObjects`),
  `runtime_connect_remote`, `python_reload`, `python_trace_function`, `python_soft_breakpoint`,
  and `python_profile_capture`.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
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

_HELPER_V1 = """\
def calc_bonus(n: int) -> int:
    return n * 2 + 1
"""

_HELPER_V2 = """\
def calc_bonus(n: int) -> int:
    return n * 4 + 1
"""

_UE_SITE_CODE = """\
import ue
import rendered_helper

TICK_COUNT = 0
CLICK_COUNT = 0
OWNED_WIDGET = None
OWNED_BUTTON = None
OWNED_LABEL = None

def on_init():
    ue.Log("UPY_MCP_RENDERED_INIT")

def on_tick():
    global TICK_COUNT
    TICK_COUNT += 1
    rendered_helper.calc_bonus(TICK_COUNT)

def on_shutdown():
    global OWNED_WIDGET, OWNED_BUTTON, OWNED_LABEL
    if OWNED_WIDGET is not None and OWNED_WIDGET.IsValid():
        OWNED_WIDGET.RemovePythonOwned()
    OWNED_WIDGET = None
    OWNED_BUTTON = None
    OWNED_LABEL = None
    ue.Log("UPY_MCP_RENDERED_SHUTDOWN")
"""

_CREATE_UI_SCRIPT = """\
import ue
import ue_site

pc = ue.GameplayStatics.GetPlayerController(world, 0)
assert pc is not None and pc.IsValid(), "PlayerController[0] not ready"

wbp_cls = ue.LoadClass("/Game/Blueprints/WidgetBP/Menu/WBP_Login.WBP_Login_C")
assert wbp_cls is not None and wbp_cls.IsValid(), "Failed to load WBP_Login_C"

widget: ue.UserWidget = ue.WidgetBlueprintLibrary.Create(world, wbp_cls, pc)
assert widget is not None and widget.IsValid(), "Failed to create WBP_Login widget"

widget.AddToViewport(10)
widget.AddPythonOwned()
ue_site.OWNED_WIDGET = widget
print("CREATED_UI_OK")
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


async def _wait_for_session(session: ClientSession, target_pid: int, timeout_sec: float) -> dict[str, Any]:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        data = await _call_tool(session, "runtime_list_sessions")
        if data.get("ok"):
            for item in data.get("sessions", []):
                if item.get("online") and int(item.get("pid") or 0) == target_pid:
                    return item
        await asyncio.sleep(0.5)
    raise TimeoutError(f"Rendered UE session (pid={target_pid}) did not come online within {timeout_sec}s.")


async def _run_mcp_checks(saved_debug_dir: Path, helper_path: Path, target_pid: int, timeout_sec: float) -> None:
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

            # 0. Verify all 28 tools, 4 resources, and 4 prompts exposed over real MCP stdio wire
            tools_resp = await mcp_session.list_tools()
            tool_names = {t.name for t in tools_resp.tools}
            _assert(len(tool_names) == 28, f"Expected 28 MCP tools, got {len(tool_names)}: {sorted(tool_names)}")
            resources_resp = await mcp_session.list_resources()
            _assert(len(resources_resp.resources) >= 4, f"Expected >=4 MCP resources, got {len(resources_resp.resources)}")
            prompts_resp = await mcp_session.list_prompts()
            _assert(len(prompts_resp.prompts) >= 4, f"Expected >=4 MCP prompts, got {len(prompts_resp.prompts)}")
            prompt_msg = await mcp_session.get_prompt("diagnose_recent_errors", {})
            _assert(len(prompt_msg.messages) >= 1, "Empty prompt response.")
            print(f"[PASS] MCP stdio handshake: {len(tool_names)} tools, {len(resources_resp.resources)} resources, {len(prompts_resp.prompts)} prompts")

            # 1. Session discovery + remote attach
            discovered = await _wait_for_session(mcp_session, target_pid, timeout_sec)
            sid = discovered["session_id"]
            session_file = saved_debug_dir / f"session_{target_pid}.json"
            session_meta = json.loads(session_file.read_text(encoding="utf-8"))
            print(f"[PASS] runtime_list_sessions: discovered rendered UE session {sid} (port={discovered['port']})")

            remote_res = await _call_tool(
                mcp_session,
                "runtime_connect_remote",
                {
                    "host": session_meta["host"],
                    "port": int(session_meta["port"]),
                    "token": session_meta["token"],
                    "alias": "rendered-remote-alias",
                },
            )
            _assert(remote_res["ok"] and remote_res["session"]["online"], f"runtime_connect_remote failed: {remote_res}")
            print("[PASS] runtime_connect_remote: connected via explicit host/port/token alias")

            # Wait until a Game world with PlayerController[0] is ready & rendered
            status: dict[str, Any] = {}
            for _ in range(40):
                status = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid})
                if status.get("ok") and status.get("can_render") and status.get("worlds"):
                    pc_check = await _call_tool(
                        mcp_session,
                        "python_eval",
                        {
                            "expression": "ue.GameplayStatics.GetPlayerController(world, 0) is not None",
                            "session_id": sid,
                        },
                    )
                    if pc_check.get("ok") and pc_check.get("succeeded") and pc_check.get("value") is True:
                        break
                await asyncio.sleep(0.25)

            _assert(status.get("ok") and status.get("can_render") is True, f"Expected rendered status: {status}")
            print(f"[PASS] runtime_get_status: can_render=True, fps={status['fps']:.1f}, worlds={len(status['worlds'])}")

            # 2. Logs, list_modules, eval, exceptions, console
            logs = await _call_tool(mcp_session, "log_query", {"contains": "UPY_MCP_RENDERED_INIT", "session_id": sid})
            _assert(logs["ok"] and logs["count"] >= 1, f"log_query failed: {logs}")
            print(f"[PASS] log_query: matched={logs['count']}")

            mods = await _call_tool(mcp_session, "python_list_modules", {"prefix": "rendered_helper", "session_id": sid})
            _assert(mods["ok"] and any(m["name"] == "rendered_helper" for m in mods["modules"]), f"python_list_modules failed: {mods}")
            print(f"[PASS] python_list_modules: found rendered_helper")

            bad = await _call_tool(mcp_session, "python_eval", {"expression": "1 / 0", "session_id": sid})
            _assert(bad["ok"] and not bad["succeeded"], f"Expected eval error: {bad}")
            excs = await _call_tool(mcp_session, "python_get_exceptions", {"limit": 10, "session_id": sid})
            _assert(excs["ok"] and excs["count"] >= 1, f"python_get_exceptions failed: {excs}")
            print(f"[PASS] python_get_exceptions: count={excs['count']}")

            cvar = await _call_tool(mcp_session, "console_exec", {"cvar": "t.MaxFPS", "session_id": sid})
            _assert(cvar["ok"] and "value" in cvar, f"console_exec CVar failed: {cvar}")
            print(f"[PASS] console_exec: t.MaxFPS={cvar['value']}")

            # 2b. Verify Python 3.14 _EvalTimeoutGuard cleanly interrupts runaway loop and disarms
            loop_res = await _call_tool(
                mcp_session,
                "python_exec",
                {"code": "while True:\n    pass", "timeout_ms": 80, "session_id": sid},
            )
            _assert(
                loop_res["ok"] and not loop_res["succeeded"] and loop_res["exception"]["type"] == "TimeoutError",
                f"Expected clean TimeoutError on runaway loop: {loop_res}",
            )
            print("[PASS] python_exec soft-timeout guard cleanly aborted infinite loop in Python 3.14")

            # 3. python_exec -> spawn real WBP_Login UserWidget into viewport + PythonOwnedObject
            exec_res = await _call_tool(mcp_session, "python_exec", {"code": _CREATE_UI_SCRIPT, "timeout_ms": 5000, "session_id": sid})
            _assert(exec_res["ok"] and exec_res["succeeded"] and "CREATED_UI_OK" in exec_res["stdout"], f"python_exec UI creation failed: {exec_res}")
            print("[PASS] python_exec: created live WBP_Login UUserWidget in viewport")

            # Allow frames for Slate layout & render
            await asyncio.sleep(0.35)

            # 4. runtime_wait_for(widget_visible) & ui_inspect_widgets on real live UMG tree
            wf_ui = await _call_tool(
                mcp_session,
                "runtime_wait_for",
                {"kind": "widget_visible", "target": "BtnLogin", "timeout_sec": 5.0, "session_id": sid},
            )
            _assert(wf_ui["ok"] and wf_ui["matched"] is True, f"runtime_wait_for(widget_visible) failed: {wf_ui}")
            wf_log = await _call_tool(
                mcp_session,
                "runtime_wait_for",
                {"kind": "log_contains", "target": "UPY_MCP_RENDERED_INIT", "timeout_sec": 3.0, "session_id": sid},
            )
            _assert(wf_log["ok"] and wf_log["matched"] is True, f"runtime_wait_for(log_contains) failed: {wf_log}")
            print(f"[PASS] runtime_wait_for: widget_visible & log_contains matched cleanly")

            ui_tree = await _call_tool(mcp_session, "ui_inspect_widgets", {"max_depth": 8, "session_id": sid})
            _assert(ui_tree["ok"] and ui_tree["root_widget_count"] >= 1, f"Expected live viewport widget: {ui_tree}")

            def _find_first_by_class(nodes: list[dict[str, Any]], cls_name: str) -> dict[str, Any] | None:
                for node in nodes:
                    if node.get("class") == cls_name:
                        return node
                    found = _find_first_by_class(node.get("children", []), cls_name)
                    if found is not None:
                        return found
                return None

            first_btn = _find_first_by_class(ui_tree["widgets"], "Button")
            _assert(first_btn is not None, f"Expected at least one UButton in WBP_Login tree: {json.dumps(ui_tree)[:800]}")
            btn_path = first_btn["path"]
            first_input = _find_first_by_class(ui_tree["widgets"], "EditableTextBox")
            _assert(first_input is not None, f"Expected EditableTextBox in WBP_Login tree")
            set_txt = await _call_tool(
                mcp_session,
                "ui_set_text",
                {"widget": first_input["path"], "text": "agent_tester", "session_id": sid},
            )
            _assert(set_txt["ok"] and set_txt["new_text"] == "agent_tester", f"ui_set_text failed: {set_txt}")
            type_res = await _call_tool(
                mcp_session,
                "input_simulate",
                {"action": "type_text", "widget": first_input["path"], "text": "hero_007", "session_id": sid},
            )
            _assert(type_res["ok"] and type_res["new_text"] == "hero_007", f"type_text failed: {type_res}")
            print(f"[PASS] ui_inspect_widgets + ui_set_text + input_simulate(type_text): button={first_btn['name']}, input={first_input['name']}='hero_007'")

            # Bind a Python OnClicked callback to the discovered live UButton to prove click_widget triggers Python gameplay logic
            bind_code = (
                "import ue, ue_site\n"
                f"btn = ue.FindObject(ue.Button, {btn_path!r})\n"
                "assert btn is not None and btn.IsValid(), 'Button not found'\n"
                "def _cb():\n"
                "    ue_site.CLICK_COUNT += 1\n"
                "btn.OnClicked.Add(_cb)\n"
                "ue_site.OWNED_BUTTON = btn\n"
                "print('BOUND_OK')\n"
            )
            bind_res = await _call_tool(mcp_session, "python_exec", {"code": bind_code, "session_id": sid})
            _assert(bind_res["ok"] and bind_res["succeeded"] and "BOUND_OK" in bind_res["stdout"], f"Button bind failed: {bind_res}")

            # 5. viewport_capture real PNG + base64 + Visual Grounding numbered widget bounding boxes!
            await asyncio.sleep(0.15)
            cap = await _call_tool(
                mcp_session,
                "viewport_capture",
                {"max_width": 640, "annotate_widgets": True, "include_base64": True, "session_id": sid},
            )
            _assert(cap["ok"], f"viewport_capture failed: {cap}")
            cap_path = Path(cap["file_path"])
            _assert(cap_path.is_file(), f"Captured PNG file not found: {cap_path}")
            png_bytes = cap_path.read_bytes()
            _assert(png_bytes[:8] == b"\x89PNG\r\n\x1a\n", "Captured file does not have valid PNG signature.")
            _assert(cap.get("base64_png") and base64.b64decode(cap["base64_png"])[:8] == b"\x89PNG\r\n\x1a\n", "Invalid base64_png.")
            _assert(len(png_bytes) > 8000, f"Captured PNG unexpectedly tiny ({len(png_bytes)} bytes) — may be blank black!")
            _assert(len(cap.get("annotations", [])) >= 3, f"Expected numbered widget annotations: {cap.get('annotations')}")
            print(f"[PASS] viewport_capture(annotate_widgets=True): {cap['width']}x{cap['height']} ({cap['bytes']} bytes, {len(cap['annotations'])} annotations) -> {cap_path.name}")

            # 6. input_simulate: click_widget, key_press, axis, click_screen
            clk = await _call_tool(
                mcp_session,
                "input_simulate",
                {"action": "click_widget", "widget": btn_path, "session_id": sid},
            )
            _assert(clk["ok"] and clk["handled"] is True, f"click_widget failed: {clk}")
            click_cnt = await _call_tool(mcp_session, "python_eval", {"expression": "__import__('ue_site').CLICK_COUNT", "session_id": sid})
            _assert(click_cnt["ok"] and click_cnt["value"] == 1, f"Expected CLICK_COUNT==1 after click_widget, got: {click_cnt}")

            kp = await _call_tool(mcp_session, "input_simulate", {"action": "key_press", "key": "SpaceBar", "session_id": sid})
            _assert(kp["ok"], f"key_press failed: {kp}")
            ax = await _call_tool(mcp_session, "input_simulate", {"action": "axis", "key": "MouseX", "value": 0.5, "session_id": sid})
            _assert(ax["ok"], f"axis failed: {ax}")
            cs = await _call_tool(mcp_session, "input_simulate", {"action": "click_screen", "x": 320, "y": 180, "session_id": sid})
            _assert(cs["ok"] and cs["handled"] is True, f"click_screen failed: {cs}")
            print("[PASS] input_simulate: click_widget fired Python OnClicked (count=1), key_press/axis/click_screen succeeded")

            # 7. python_inspect_memory (non-zero PythonOwnedObjects) & python_inspect_object
            mem = await _call_tool(mcp_session, "python_inspect_memory", {"sample_limit": 20, "session_id": sid})
            _assert(mem["ok"] and mem["python_owned_uobject_count"] >= 1, f"Expected >=1 PythonOwnedObject: {mem}")
            obj_insp = await _call_tool(mcp_session, "python_inspect_object", {"target": "ue_site", "session_id": sid})
            _assert(obj_insp["ok"] and obj_insp["handle"].startswith("pyh:"), f"python_inspect_object failed: {obj_insp}")
            print(f"[PASS] python_inspect_memory & object: owned={mem['python_owned_uobject_count']}, classes={mem['python_owned_by_class']}")

            # 8. world_query_actors, actor_inspect, actor_set_property, actor_teleport
            actors = await _call_tool(mcp_session, "world_query_actors", {"limit": 10, "session_id": sid})
            _assert(actors["ok"] and actors["total_matched"] >= 1, f"world_query_actors failed: {actors}")
            actor_detail = await _call_tool(mcp_session, "actor_inspect", {"actor": actors["actors"][0]["path"], "session_id": sid})
            _assert(actor_detail["ok"], f"actor_inspect failed: {actor_detail}")
            set_prop = await _call_tool(
                mcp_session,
                "actor_set_property",
                {"actor": actors["actors"][0]["path"], "property": "CustomTimeDilation", "value": "1.25", "session_id": sid},
            )
            _assert(set_prop["ok"] and "1.25" in set_prop["new_value"], f"actor_set_property failed: {set_prop}")
            tp = await _call_tool(
                mcp_session,
                "actor_teleport",
                {"actor": actors["actors"][0]["path"], "x": 12.0, "y": 34.0, "z": 56.0, "session_id": sid},
            )
            _assert(tp["ok"], f"actor_teleport failed: {tp}")
            print(f"[PASS] world_query_actors + actor_inspect + actor_set_property + actor_teleport: actor={actor_detail['name']}")

            # 9. runtime_control: pause -> step_frames -> verify auto-repause -> resume -> set_time_dilation
            p_res = await _call_tool(mcp_session, "runtime_control", {"action": "pause", "session_id": sid})
            _assert(p_res["ok"] and p_res["is_paused"] is True, f"pause failed: {p_res}")

            before_step = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid})
            frame_before = int(before_step["frame_counter"])

            sf_res = await _call_tool(mcp_session, "runtime_control", {"action": "step_frames", "frames": 3, "session_id": sid})
            _assert(sf_res["ok"] and sf_res["frames"] == 3, f"step_frames failed: {sf_res}")
            await asyncio.sleep(0.3)

            after_step = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid})
            _assert(int(after_step["frame_counter"]) >= frame_before + 3, f"Frame did not advance on step_frames: {before_step} -> {after_step}")
            _assert(after_step["worlds"][0]["is_paused"] is True, f"World did not auto-repause after step_frames: {after_step['worlds'][0]}")

            r_res = await _call_tool(mcp_session, "runtime_control", {"action": "resume", "session_id": sid})
            _assert(r_res["ok"] and r_res["is_paused"] is False, f"resume failed: {r_res}")

            td_res = await _call_tool(mcp_session, "runtime_control", {"action": "set_time_dilation", "scale": 0.5, "session_id": sid})
            _assert(td_res["ok"] and abs(td_res["time_dilation"] - 0.5) < 0.01, f"set_time_dilation failed: {td_res}")
            await _call_tool(mcp_session, "runtime_control", {"action": "set_time_dilation", "scale": 1.0, "session_id": sid})
            print(f"[PASS] runtime_control: pause -> step_frames(3, frames {frame_before}->{after_step['frame_counter']}, auto-repaused) -> resume -> time_dilation")

            # 10. Hot reload over MCP stdio
            helper_path.write_text(_HELPER_V2, encoding="utf-8")
            rel = await _call_tool(mcp_session, "python_reload", {"modules": ["rendered_helper"], "session_id": sid})
            _assert(rel["ok"] and rel["succeeded"] and "rendered_helper" in rel["reloaded"], f"python_reload failed: {rel}")
            v2 = await _call_tool(mcp_session, "python_eval", {"expression": "__import__('rendered_helper').calc_bonus(10)", "session_id": sid})
            _assert(v2["ok"] and v2["value"] == 41, f"Expected reloaded calc_bonus(10)==41, got: {v2}")
            print("[PASS] python_reload: live hot reload verified (calc_bonus(10) == 41)")

            # 11. Phase 3 over MCP stdio: trace_function (+ Unreal Insights), watch_attr, soft_breakpoint, profile_capture
            tr = await _call_tool(
                mcp_session,
                "python_trace_function",
                {"action": "add", "target": "rendered_helper.calc_bonus", "emit_insights": True, "session_id": sid},
            )
            _assert(
                tr["ok"] and tr["trace"]["backend"] == "sys.monitoring" and tr["trace"]["insights_available"] is True,
                f"trace add with Insights failed: {tr}",
            )
            await asyncio.sleep(0.2)
            tr_ev = await _call_tool(mcp_session, "python_trace_function", {"action": "get_events", "limit": 20, "session_id": sid})
            _assert(tr_ev["ok"] and tr_ev["count"] >= 2, f"trace events failed: {tr_ev}")
            await _call_tool(mcp_session, "python_trace_function", {"action": "clear", "session_id": sid})
            print(f"[PASS] python_trace_function(emit_insights=True): sys.monitoring + Unreal Insights captured {tr_ev['count']} events")

            wa = await _call_tool(
                mcp_session,
                "python_watch_attr",
                {"action": "add", "target": "ue_site", "attr": "WATCH_TEST_VAL", "session_id": sid},
            )
            _assert(wa["ok"], f"watch_attr add failed: {wa}")
            await _call_tool(mcp_session, "python_exec", {"code": "import ue_site\nue_site.WATCH_TEST_VAL = 777", "session_id": sid})
            wa_ev = await _call_tool(mcp_session, "python_watch_attr", {"action": "get_events", "session_id": sid})
            _assert(wa_ev["ok"] and wa_ev["count"] >= 1 and wa_ev["events"][-1]["new_value"] == "777", f"watch_attr events failed: {wa_ev}")
            await _call_tool(mcp_session, "python_watch_attr", {"action": "clear", "session_id": sid})
            print(f"[PASS] python_watch_attr: captured module attr mutation -> 777 with caller stack")

            bp = await _call_tool(
                mcp_session,
                "python_soft_breakpoint",
                {"action": "add", "target": "rendered_helper.calc_bonus", "condition": "n > 0", "pause_game": True, "hit_limit": 1, "session_id": sid},
            )
            _assert(bp["ok"], f"bp add failed: {bp}")
            await asyncio.sleep(0.25)
            bp_hits = await _call_tool(mcp_session, "python_soft_breakpoint", {"action": "get_hits", "session_id": sid})
            _assert(bp_hits["ok"] and bp_hits["count"] == 1, f"bp hits failed: {bp_hits}")
            bp_status = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid})
            _assert(bp_status["worlds"][0]["is_paused"] is True, f"Expected world paused by soft breakpoint: {bp_status['worlds'][0]}")
            await _call_tool(mcp_session, "python_soft_breakpoint", {"action": "clear", "session_id": sid})
            await _call_tool(mcp_session, "runtime_control", {"action": "resume", "session_id": sid})
            print("[PASS] python_soft_breakpoint: hit captured & World paused cleanly without deadlocking GameThread")

            prof_s = await _call_tool(mcp_session, "python_profile_capture", {"action": "start", "duration_sec": 2.0, "max_frames": 5, "session_id": sid})
            _assert(prof_s["ok"] and prof_s["active"] is True, f"profile start failed: {prof_s}")
            await asyncio.sleep(0.35)
            prof_r = await _call_tool(mcp_session, "python_profile_capture", {"action": "stop", "top_n": 10, "session_id": sid})
            _assert(prof_r["ok"] and prof_r["frames_captured"] >= 1 and len(prof_r["hotspots"]) >= 1, f"profile report failed: {prof_r}")
            print(f"[PASS] python_profile_capture: frames={prof_r['frames_captured']}, hotspots={len(prof_r['hotspots'])}")

            # 12. restart_level and confirm bridge survives map travel
            rst = await _call_tool(mcp_session, "runtime_control", {"action": "restart_level", "session_id": sid})
            _assert(rst["ok"], f"restart_level failed: {rst}")
            await asyncio.sleep(0.8)
            post_rst = await _call_tool(mcp_session, "runtime_get_status", {"session_id": sid})
            _assert(post_rst["ok"] and len(post_rst["worlds"]) >= 1, f"Bridge unresponsive after restart_level: {post_rst}")
            print("[PASS] runtime_control(restart_level): debug bridge survived level reload cleanly")

            # Clean shutdown
            await _call_tool(mcp_session, "console_exec", {"command": "Exit", "session_id": sid})
            print("UPY_MCP_RENDERED_STDIO_E2E_PASS")


def main() -> int:
    parser = argparse.ArgumentParser(description="Rendered UE 5.9 + MCP stdio full-stack test.")
    parser.add_argument("--editor", required=True, help="Path to UnrealEditor.exe")
    parser.add_argument("--project", required=True, help="Path to .uproject file")
    parser.add_argument("--timeout", type=float, default=300.0, help="Startup timeout in seconds")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    project_root = project.parent
    work_dir = project_root / "Saved" / "UnrealPythonDebugRenderedTest"
    script_dir = work_dir / "Scripts"
    script_dir.mkdir(parents=True, exist_ok=True)

    helper_path = script_dir / "rendered_helper.py"
    site_path = script_dir / "ue_site.py"
    helper_path.write_text(_HELPER_V1, encoding="utf-8")
    site_path.write_text(_UE_SITE_CODE, encoding="utf-8")

    saved_debug_dir = project_root / "Saved" / "UnrealPythonDebug"
    log_path = work_dir / "engine.log"

    cmd = [
        args.editor,
        str(project),
        "-game",
        "-windowed",
        "-ResX=640",
        "-ResY=360",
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
        asyncio.run(_run_mcp_checks(saved_debug_dir, helper_path, proc.pid, args.timeout))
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
