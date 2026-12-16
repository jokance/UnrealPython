"""Generate or merge workspace MCP configuration for UnrealPython Runtime Debug MCP.

Usage:
    python install_mcp_config.py --project-dir D:/Projects/MyGame --mode debug
    python install_mcp_config.py --project-dir . --targets mcp,vscode --mode full
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Install UnrealPythonDebug MCP server config into a UE project workspace.")
    parser.add_argument("--project-dir", type=Path, default=Path.cwd(), help="Unreal Engine project root directory")
    parser.add_argument("--mode", choices=("readonly", "debug", "full"), default="debug", help="Permission mode")
    parser.add_argument("--server-name", default="unreal-python-debug", help="MCP server entry name")
    parser.add_argument("--python", default="python", help="Python executable command")
    parser.add_argument(
        "--targets",
        default="mcp,vscode",
        help="Comma-separated targets to write: mcp (.mcp.json), vscode (.vscode/mcp.json)",
    )
    args = parser.parse_args()

    project_dir = args.project_dir.resolve()
    mcp_tool_dir = Path(__file__).resolve().parent
    saved_debug_dir = (project_dir / "Saved" / "UnrealPythonDebug").resolve()
    targets = {t.strip().lower() for t in args.targets.split(",") if t.strip()}

    if "mcp" in targets:
        mcp_path = project_dir / ".mcp.json"
        cfg = _load_json(mcp_path)
        servers = cfg.setdefault("mcpServers", {})
        servers[args.server_name] = {
            "command": args.python,
            "args": [
                "-m",
                "unreal_python_mcp",
                "--mode",
                args.mode,
                "--saved-dir",
                saved_debug_dir.as_posix(),
            ],
            "env": {
                "PYTHONPATH": mcp_tool_dir.as_posix(),
            },
        }
        _write_json(mcp_path, cfg)
        print(f"Updated {mcp_path}")

    if "vscode" in targets:
        vscode_path = project_dir / ".vscode" / "mcp.json"
        cfg = _load_json(vscode_path)
        servers = cfg.setdefault("servers", {})
        servers[args.server_name] = {
            "type": "stdio",
            "command": args.python,
            "args": [
                "-m",
                "unreal_python_mcp",
                "--mode",
                args.mode,
                "--saved-dir",
                "${workspaceFolder}/Saved/UnrealPythonDebug",
            ],
            "env": {
                "PYTHONPATH": mcp_tool_dir.as_posix(),
            },
        }
        _write_json(vscode_path, cfg)
        print(f"Updated {vscode_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
