"""One-command Android ADB port forwarding helper for UnrealPythonDebug / UnrealPythonMCP.

Usage:
    python adb_forward.py --device-port 19876 --local-port 19876 --token <token>
    python adb_forward.py --serial <adb_serial> --remove
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path


def _adb_cmd(serial: str, *args: str) -> list[str]:
    cmd = ["adb"]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return cmd


def main() -> int:
    parser = argparse.ArgumentParser(description="Forward UnrealPythonDebug port from an Android device via adb.")
    parser.add_argument("--serial", default="", help="Optional adb device serial")
    parser.add_argument("--local-port", type=int, default=19876, help="Host localhost port (default: 19876)")
    parser.add_argument("--device-port", type=int, default=19876, help="Device UnrealPythonDebug port (default: 19876)")
    parser.add_argument("--token", default="", help="Bearer token passed via -UPyDebugToken=<token> on Android")
    parser.add_argument("--saved-dir", type=Path, default=None, help="Optional Saved/UnrealPythonDebug dir to write a discovery json")
    parser.add_argument("--remove", action="store_true", help="Remove the port forward instead of creating it")
    args = parser.parse_args()

    if args.remove:
        cmd = _adb_cmd(args.serial, "forward", "--remove", f"tcp:{args.local_port}")
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
        print(proc.stdout.strip() or proc.stderr.strip() or f"Removed tcp:{args.local_port}")
        return proc.returncode

    cmd = _adb_cmd(args.serial, "forward", f"tcp:{args.local_port}", f"tcp:{args.device_port}")
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"adb forward failed: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    print(f"Forwarded host 127.0.0.1:{args.local_port} -> android:{args.device_port}")

    headers = {"Accept": "application/json"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    health_url = f"http://127.0.0.1:{args.local_port}/health"
    req = urllib.request.Request(health_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        print(f"Health check OK: {json.dumps(health, ensure_ascii=False)}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(
            f"Port forwarded, but /health check failed ({exc}). "
            "Ensure the Android app is running with -UPyDebugPort=<port> -UPyDebugToken=<token>.",
            file=sys.stderr,
        )
        return 1

    if args.saved_dir is not None:
        args.saved_dir.mkdir(parents=True, exist_ok=True)
        session_id = str(health.get("session_id") or f"android-{args.local_port}")
        session_file = args.saved_dir / f"session_android_{args.local_port}.json"
        payload = {
            "session_id": session_id,
            "pid": int(health.get("pid") or 0),
            "host": "127.0.0.1",
            "port": args.local_port,
            "token": args.token,
            "project": "AndroidDevice",
            "build_target": "AndroidGame",
            "platform": "Android",
        }
        session_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Wrote discovery file: {session_file}")

    print(
        "You can now call MCP tool `runtime_connect_remote` with:\n"
        f"  host='127.0.0.1', port={args.local_port}, token='{args.token}', alias='android'"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
