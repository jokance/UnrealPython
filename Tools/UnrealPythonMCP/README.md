# UnrealPython Runtime Debug MCP

English | [中文](README.zh.md)

Companion MCP debugging suite for `UnrealPython` (embedded Python 3.14 runtime gameplay scripting), composed of two decoupled layers:

1. **In-Engine `UnrealPythonDebug` Module** (`Source/UnrealPythonDebug`, active in `!UE_BUILD_SHIPPING`, completely stripped in Shipping builds):
   * Runs a lightweight background I/O thread serving HTTP/1.1 JSON-RPC 2.0 with Bearer token authentication and dispatches all engine/Python requests via a lock-free MPSC queue onto the GameThread `FTSTicker` (under `FUPyScopedGIL`).
   * Automatically writes a session discovery file to `Saved/UnrealPythonDebug/session_<PID>.json` on startup and cleans it up on exit.
   * Bundles the in-process Python 3.14 debug agent (`Content/Python/ue_debug_agent.py`) with `sys.excepthook` ring buffering, soft-timeout-guarded `eval`/`exec`, structured `ue_hotreload` reporting, weak-reference object handles, Python 3.14 `sys.monitoring` non-blocking function tracing, conditional soft breakpoints, and frame/function profiling.
2. **External Host MCP Server** (`Tools/UnrealPythonMCP`):
   * Built with the official `mcp` Python SDK (`FastMCP`), supporting `stdio`, `streamable-http`, and `sse`.
   * Survives PIE/Standalone restarts and crashes, retaining pre-disconnect cached logs and exceptions.
   * Enforces three permission tiers: `--mode readonly | debug | full`.

---

## Quick Setup

### 1. Install Dependencies (Host Python 3.11+)

```powershell
pip install -e Plugins\UnrealPython\Tools\UnrealPythonMCP
```

Alternatively, point `PYTHONPATH` to `Plugins/UnrealPython/Tools/UnrealPythonMCP` and run `python -m unreal_python_mcp` (requires `mcp>=1.10.0`).

### 2. MCP Client Configuration (One-Command or Manual)

Generate workspace `.mcp.json` and `.vscode/mcp.json` automatically for any UE project:

```powershell
python Plugins\UnrealPython\Tools\UnrealPythonMCP\install_mcp_config.py --project-dir . --mode debug
```

Or configure your MCP client manually (Claude Code / Cursor / Codex / Antigravity):

```json
{
  "mcpServers": {
    "unreal-python-debug": {
      "command": "python",
      "args": [
        "-m",
        "unreal_python_mcp",
        "--mode",
        "debug",
        "--saved-dir",
        "D:/Projects/MyProject/Saved/UnrealPythonDebug"
      ],
      "env": {
        "PYTHONPATH": "D:/Projects/MyProject/Plugins/UnrealPython/Tools/UnrealPythonMCP"
      }
    }
  }
}
```

> Use `--mode full` to allow multi-statement `python_exec`, or `--mode readonly` to restrict agents to read-only inspection.

### 3. Engine Launch Overrides (Optional)

Enabled automatically in non-Shipping, non-commandlet builds (binding `127.0.0.1` on an OS-assigned free port). Configurable in **Project Settings -> Plugins -> Unreal Python -> Debug** or overridden via command line:

* `-NoUPyDebug`: disable the debug bridge server.
* `-UPyDebugPort=19876`: bind a fixed TCP port (recommended for Android / remote debugging).
* `-UPyDebugHost=127.0.0.1`: bind IPv4 address.
* `-UPyDebugToken=my_secret_token`: set an explicit Bearer token.

### 4. Multiplayer PIE Debugging (Disable `Run Under One Process`)

When testing multiplayer in PIE (Dedicated/Listen Server + Clients), disable **Editor Preferences -> Level Editor -> Play -> Multiplayer Options -> Run Under One Process**. Each PIE instance will launch as an independent OS process with its own isolated Python 3.14 VM, log buffer, and `Saved/UnrealPythonDebug/session_<PID>.json` file, allowing one MCP server to discover and route to every instance cleanly by `session_id`.

### 5. Android & iOS Device Debugging (`adb_forward.py` / `iproxy_forward.py`)

* **Android (zero-arg auto-discovery)**: Development Android builds automatically log a `UPY_DEBUG_READY` line containing port and token. Simply run:
  ```powershell
  python Plugins\UnrealPython\Tools\UnrealPythonMCP\adb_forward.py
  ```
  Or specify `--device-port 19876 --local-port 19876 --token devtoken` explicitly.
* **iOS (USB via `libimobiledevice` `iproxy`)**:
  ```bash
  python Plugins/UnrealPython/Tools/UnrealPythonMCP/iproxy_forward.py --device-port 19876 --token <token>
  ```
* Then call MCP tool `runtime_connect_remote(host="127.0.0.1", port=19876, token="<token>", alias="mobile")`.

---

## All 29 MCP Tools, 4 Resources & 4 Prompts

* **Session, Control & Waiting**: `runtime_list_sessions`, `runtime_connect_remote`, `runtime_get_status`, `runtime_control`, `runtime_wait_for`, `console_exec`
* **Logs, Exceptions & Hot Reload**: `log_query`, `python_get_exceptions`, `python_reload`, `python_eval`, `python_exec`
* **World, Actor, UI, Visual Grounding & Input**: `world_query_actors`, `actor_inspect`, `actor_set_property`, `actor_teleport`, `ui_inspect_widgets`, `ui_set_text`, `viewport_capture` (`annotate_widgets` / `highlight_actors`), `input_simulate` (`type_text` / `click_widget` / `click_screen` / `key_*` / `axis`)
* **Multiplayer Replication Diagnostics**: `net_inspect_replication`, `net_diff_actor`
* **Python 3.14 Inspection, Watchers & Insights (`sys.monitoring`)**: `python_inspect_object`, `python_list_modules`, `python_inspect_memory`, `python_trace_function` (function/method/class/module batch + `emit_insights=True`), `python_insights_capture` (short-window global project-script Unreal Insights call tree), `python_watch_attr`, `python_soft_breakpoint`, `python_profile_capture`
* **MCP Resources**: `ue://sessions`, `ue://status`, `ue://logs/recent`, `ue://exceptions/recent`
* **MCP Prompts**: `diagnose_recent_errors`, `hot_reload_and_verify`, `profile_frame_spikes`, `debug_multiplayer_desync`
