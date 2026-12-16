"""iOS USB port forwarding helper (`iproxy`) for UnrealPythonDebug / UnrealPythonMCP.

Requires `libimobiledevice` (`iproxy`) installed on the host machine (e.g. `brew install libimobiledevice`).

Usage:
    python iproxy_forward.py --device-port 19876 --local-port 19876 --token <token>
    python iproxy_forward.py --udid <device_udid> --device-port 19876 --token <token> --saved-dir Saved/UnrealPythonDebug
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Forward UnrealPythonDebug port from an iOS device via iproxy.")
    parser.add_argument("--udid", default="", help="Optional iOS device UDID")
    parser.add_argument("--local-port", type=int, default=19876, help="Host localhost port (default: 19876)")
    parser.add_argument("--device-port", type=int, default=19876, help="iOS device UnrealPythonDebug port (default: 19876)")
    parser.add_argument("--token", default="", help="Bearer token from UPY_DEBUG_READY log or -UPyDebugToken")
    parser.add_argument("--saved-dir", type=Path, default=None, help="Optional Saved/UnrealPythonDebug dir to write discovery json")
    args = parser.parse_args()

    cmd = ["iproxy", f"{args.local_port}:{args.device_port}"]
    if args.udid:
        cmd.extend(["-u", args.udid])

    try:
        proc = subprocess.Popen(cmd)
    except FileNotFoundError:
        print("`iproxy` not found. Install libimobiledevice (e.g. `brew install libimobiledevice`).", file=sys.stderr)
        return 1

    print(f"Started iproxy: 127.0.0.1:{args.local_port} -> iOS:{args.device_port} (Press Ctrl+C to stop)")
    time.sleep(0.8)

    headers = {"Accept": "application/json"}
    if args.token:
        headers["Authorization"] = f"Bearer {args.token}"

    health_url = f"http://127.0.0.1:{args.local_port}/health"
    req = urllib.request.Request(health_url, headers=headers, method="GET")
    session_file: Path | None = None
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        print(f"Health check OK: {json.dumps(health, ensure_ascii=False)}")
        if args.saved_dir is not None:
            args.saved_dir.mkdir(parents=True, exist_ok=True)
            session_id = str(health.get("session_id") or f"ios-{args.local_port}")
            session_file = args.saved_dir / f"session_ios_{args.local_port}.json"
            payload = {
                "session_id": session_id,
                "pid": int(health.get("pid") or 0),
                "host": "127.0.0.1",
                "port": args.local_port,
                "token": args.token,
                "project": "iOSDevice",
                "build_target": "iOSGame",
                "platform": "IOS",
            }
            session_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            print(f"Wrote discovery file: {session_file}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"Warning: initial /health probe failed ({exc}); keeping iproxy tunnel running.", file=sys.stderr)

    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait(timeout=5.0)
        return 0
    finally:
        if session_file is not None and session_file.exists():
            session_file.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
