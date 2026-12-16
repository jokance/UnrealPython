"""One-command Android ADB port forwarding & logcat auto-discovery helper for UnrealPythonDebug / UnrealPythonMCP.

Usage:
    # Zero-arg auto-discovery from `adb logcat` (`UPY_DEBUG_READY` line):
    python adb_forward.py

    # Explicit port / token:
    python adb_forward.py --device-port 19876 --local-port 19876 --token <token>
    python adb_forward.py --serial <adb_serial> --remove
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

_READY_PATTERN = re.compile(
    r"UPY_DEBUG_READY\s+host=(?P<host>\S+)\s+port=(?P<port>\d+)\s+token=(?P<token>\S+)\s+session=(?P<session>\S+)\s+pid=(?P<pid>\d+)"
)


def _adb_cmd(serial: str, *args: str) -> list[str]:
    cmd = ["adb"]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return cmd


def _discover_from_logcat(serial: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        _adb_cmd(serial, "logcat", "-d", "-v", "raw", "-s", "UE:V"),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return 0, "", ""
    matches = list(_READY_PATTERN.finditer(proc.stdout))
    if not matches:
        return 0, "", ""
    last = matches[-1]
    return int(last.group("port")), last.group("token"), last.group("session")


def main() -> int:
    parser = argparse.ArgumentParser(description="Forward UnrealPythonDebug port from an Android device via adb.")
    parser.add_argument("--serial", default="", help="Optional adb device serial")
    parser.add_argument("--local-port", type=int, default=0, help="Host localhost port (defaults to device port)")
    parser.add_argument("--device-port", type=int, default=0, help="Device UnrealPythonDebug port (0 = auto-discover via logcat)")
    parser.add_argument("--token", default="", help="Bearer token (empty = auto-discover via logcat)")
    parser.add_argument("--saved-dir", type=Path, default=None, help="Optional Saved/UnrealPythonDebug dir to write a discovery json")
    parser.add_argument("--remove", action="store_true", help="Remove the port forward instead of creating it")
    args = parser.parse_args()

    if args.remove:
        remove_port = args.local_port or args.device_port or 19876
        cmd = _adb_cmd(args.serial, "forward", "--remove", f"tcp:{remove_port}")
        proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
        print(proc.stdout.strip() or proc.stderr.strip() or f"Removed tcp:{remove_port}")
        return proc.returncode

    device_port = args.device_port
    token = args.token
    if device_port <= 0 or not token:
        auto_port, auto_token, auto_session = _discover_from_logcat(args.serial)
        if auto_port > 0:
            if device_port <= 0:
                device_port = auto_port
            if not token:
                token = auto_token
            print(f"Auto-discovered Android debug bridge from logcat: port={device_port}, session={auto_session}")

    if device_port <= 0:
        device_port = 19876
    local_port = args.local_port if args.local_port > 0 else device_port

    cmd = _adb_cmd(args.serial, "forward", f"tcp:{local_port}", f"tcp:{device_port}")
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"adb forward failed: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    print(f"Forwarded host 127.0.0.1:{local_port} -> android:{device_port}")

    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    health_url = f"http://127.0.0.1:{local_port}/health"
    req = urllib.request.Request(health_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        print(f"Health check OK: {json.dumps(health, ensure_ascii=False)}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(
            f"Port forwarded, but /health check failed ({exc}). "
            "Ensure the Android Development build is running and UPY_DEBUG_READY was logged.",
            file=sys.stderr,
        )
        return 1

    if args.saved_dir is not None:
        args.saved_dir.mkdir(parents=True, exist_ok=True)
        session_id = str(health.get("session_id") or f"android-{local_port}")
        session_file = args.saved_dir / f"session_android_{local_port}.json"
        payload = {
            "session_id": session_id,
            "pid": int(health.get("pid") or 0),
            "host": "127.0.0.1",
            "port": local_port,
            "token": token,
            "project": "AndroidDevice",
            "build_target": "AndroidGame",
            "platform": "Android",
        }
        session_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Wrote discovery file: {session_file}")

    print(
        "You can now call MCP tool `runtime_connect_remote` with:\n"
        f"  host='127.0.0.1', port={local_port}, token='{token}', alias='android'"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
