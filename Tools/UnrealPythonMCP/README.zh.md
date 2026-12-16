# UnrealPython Runtime Debug MCP

[English](README.md) | 中文

面向 `UnrealPython`（Python 3.14 运行时玩法脚本）的配套 MCP 调试套件，由两部分组成：

1. **引擎侧 `UnrealPythonDebug` 模块**（位于 `Source/UnrealPythonDebug`，`!UE_BUILD_SHIPPING` 生效）：
   * 后台 I/O 线程监听本地 TCP/HTTP JSON-RPC（Bearer Token 鉴权），将请求经无锁 MPSC 队列派发至 GameThread 的 `FTSTicker` 安全执行，避免网络线程触碰 UObject 或 GIL 死锁。
   * 启动时自动在 `Saved/UnrealPythonDebug/session_<PID>.json` 写入会话发现文件，退出时自动清理。
   * 内嵌 Python 3.14 调试代理 `Content/Python/ue_debug_agent.py`，支持 `sys.excepthook`、受控 `eval/exec`、`ue_hotreload` 结构化报告、对象弱引用句柄表、`sys.monitoring` 非阻塞函数追踪、条件软断点与帧/函数性能剖析。
2. **宿主机常驻 MCP Server**（位于 `Tools/UnrealPythonMCP`）：
   * 支持 `stdio` 与 `streamable-http`，抗 PIE/Standalone 重启与崩溃（断线后保留预缓存的日志和异常）。
   * 支持权限分级：`--mode readonly | debug | full`。

---

## 快速配置

### 1. 安装依赖（宿主机 Python 3.11+）

```powershell
pip install -e Plugins\UnrealPython\Tools\UnrealPythonMCP
```

或直接设置 `PYTHONPATH=Plugins\UnrealPython\Tools\UnrealPythonMCP` 并运行 `python -m unreal_python_mcp`（需已安装 `mcp>=1.10.0`）。

### 2. MCP 客户端配置（一键生成或手动配置）

在任意 UE 项目根目录运行以下命令，即可自动写入 `.mcp.json` 与 `.vscode/mcp.json`：

```powershell
python Plugins\UnrealPython\Tools\UnrealPythonMCP\install_mcp_config.py --project-dir . --mode debug
```

或手动添加到 MCP 客户端配置（Claude Code / Cursor / Codex / Antigravity）：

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
        "D:/Projects/SilverGame/Saved/UnrealPythonDebug"
      ],
      "env": {
        "PYTHONPATH": "D:/Projects/SilverGame/Plugins/UnrealPython/Tools/UnrealPythonMCP"
      }
    }
  }
}
```

> 如需允许 `python_exec` 执行多行脚本，将 `--mode` 改为 `full`；若只想开放只读诊断，使用 `--mode readonly`。

### 3. 引擎启动参数覆盖（可选）

默认在非 Shipping 且非 Commandlet 构建下自动启用（绑定 `127.0.0.1` 随机空闲端口）。支持以下命令行覆盖：

* `-NoUPyDebug`：禁用调试桥接服务。
* `-UPyDebugPort=19876`：固定监听端口（适合 Android / 远程调试）。
* `-UPyDebugHost=127.0.0.1`：绑定地址。
* `-UPyDebugToken=my_secret_token`：固定 Bearer Token。

### 4. 多人联机 PIE 调试（请关闭 `Run Under One Process`）

多人联机 PIE（Dedicated/Listen Server + 多客户端）调试时，请在 **Editor Preferences -> Level Editor -> Play -> Multiplayer Options** 中取消勾选 **`Run Under One Process`**。每个实例将以独立进程运行，各自拥有完全隔离的 Python 3.14 VM、日志缓冲与 `Saved/UnrealPythonDebug/session_<PID>.json`，宿主机单个 MCP Server 会自动发现所有实例并按 `session_id` 精确路由。

### 5. Android & iOS 真机调试（`adb_forward.py` / `iproxy_forward.py`）

* **Android（支持 logcat 零参数自动发现）**：Android 开发包启动时会自动向日志输出包含端口和 Token 的 `UPY_DEBUG_READY` 标记，直接运行：
  ```powershell
  python Plugins\UnrealPython\Tools\UnrealPythonMCP\adb_forward.py
  ```
  也可手动传入 `--device-port 19876 --local-port 19876 --token devtoken`。
* **iOS（依赖 `libimobiledevice` 的 `iproxy`）**：
  ```bash
  python Plugins/UnrealPython/Tools/UnrealPythonMCP/iproxy_forward.py --device-port 19876 --token <token>
  ```
* 随后在 Agent 中调用 `runtime_connect_remote(host="127.0.0.1", port=19876, token="<token>", alias="mobile")` 即可调试真机。

---

## 全部 29 个 MCP 工具、4 个 Resources 与 4 个 Prompts

* **会话、控制与等待**：`runtime_list_sessions`、`runtime_connect_remote`、`runtime_get_status`、`runtime_control`、`runtime_wait_for`、`console_exec`
* **日志、异常与热重载**：`log_query`、`python_get_exceptions`、`python_reload`、`python_eval`、`python_exec`
* **场景、Actor、UI、视觉标注与输入**：`world_query_actors`、`actor_inspect`、`actor_set_property`、`actor_teleport`、`ui_inspect_widgets`、`ui_set_text`、`viewport_capture`（支持 `annotate_widgets` / `highlight_actors`）、`input_simulate`（支持 `type_text` / `click_widget` / `click_screen` / `key_*` / `axis`）
* **多人网络复制诊断**：`net_inspect_replication`、`net_diff_actor`
* **Python 3.14 观测、属性监视与 Insights 联动**：`python_inspect_object`、`python_list_modules`、`python_inspect_memory`、`python_trace_function`（支持单函数/类/整模块批量挂载 + `emit_insights=True`）、`python_insights_capture`（短时全局项目脚本 Unreal Insights 调用树录制）、`python_watch_attr`、`python_soft_breakpoint`、`python_profile_capture`
* **MCP Resources**：`ue://sessions`、`ue://status`、`ue://logs/recent`、`ue://exceptions/recent`
* **MCP Prompts**：`diagnose_recent_errors`、`hot_reload_and_verify`、`profile_frame_spikes`、`debug_multiplayer_desync`
