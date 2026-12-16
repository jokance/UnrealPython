"""Run the UnrealPython P0 audit regression tests in a real headless UE -game session.

Usage:
    python run_p0_regression_engine_test.py --editor <UnrealEditor-Cmd.exe> --project <Project.uproject>
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Run UnrealPython P0 regression tests in headless UE.")
    parser.add_argument("--editor", required=True, help="Path to UnrealEditor-Cmd executable")
    parser.add_argument("--project", required=True, help="Path to .uproject file")
    parser.add_argument("--timeout", type=float, default=180.0, help="Session timeout in seconds")
    parser.add_argument("--filter", default="", help="Optional substring filter for test names")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    work_dir = project.parent / "Saved" / "UnrealPythonP0RegressionTest"
    script_dir = work_dir / "Scripts"
    if script_dir.exists():
        shutil.rmtree(script_dir)
    script_dir.mkdir(parents=True, exist_ok=True)

    result_path = work_dir / "result.txt"
    result_path.unlink(missing_ok=True)
    shutdown_path = work_dir / "shutdown_ok.txt"
    shutdown_path.unlink(missing_ok=True)
    log_path = work_dir / "engine.log"

    src_dir = Path(__file__).resolve().parent / "p0_regression_engine_test"
    for py_file in src_dir.glob("*.py"):
        shutil.copy(py_file, script_dir / py_file.name)

    if args.filter:
        (work_dir / "filter.txt").write_text(args.filter, encoding="utf-8")
    else:
        (work_dir / "filter.txt").unlink(missing_ok=True)

    command = [
        args.editor,
        str(project),
        "-game",
        "-nullrhi",
        "-DisablePython",
        "-unattended",
        "-nosplash",
        "-nosound",
        f"-ini:Game:[UnrealPython]:ScriptPath={script_dir.relative_to(project.parent).as_posix()}",
        f"-abslog={log_path}",
    ]

    try:
        process = subprocess.run(command, timeout=args.timeout, check=False)
    except subprocess.TimeoutExpired:
        print(f"FAIL: UE session timed out after {args.timeout:.0f}s (possible deadlock). See {log_path}")
        return 1

    result = result_path.read_text(encoding="utf-8") if result_path.is_file() else ""
    print(result or f"No result written. See {log_path}")
    if process.returncode != 0:
        print(f"FAIL: Engine exited with code {process.returncode}. See {log_path}")
        return 1
    lines = [line.strip() for line in result.splitlines() if line.strip()]
    if not (lines and lines[-1] == "DONE failures=0"):
        return 1
    if not shutdown_path.is_file() or shutdown_path.read_text(encoding="utf-8").strip() != "SHUTDOWN_OK":
        print(f"FAIL: on_shutdown did not complete cleanly before GExitPurge. See {log_path}")
        return 1
    print("PASS BUG-06_on_shutdown_before_exit_purge")
    return 0


if __name__ == "__main__":
    sys.exit(main())
