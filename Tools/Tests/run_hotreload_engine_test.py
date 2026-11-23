"""Run the hot reload engine test (hotreload_engine_test/ue_site.py) in a headless -game session.

    python run_hotreload_engine_test.py --editor <UnrealEditor-Cmd> --project <MyProject.uproject>

The test gets a script directory of its own under the project's Saved folder, so the project's scripts are neither
loaded nor touched. The project must have the UnrealPython plugin enabled and built. Exits with 0 when every check
passed.
"""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the UnrealPython hot reload engine test.")
    parser.add_argument("--editor", required=True, help="path of the UnrealEditor-Cmd executable")
    parser.add_argument("--project", required=True, help="path of the .uproject file")
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds after which the session is stopped")
    arguments = parser.parse_args()

    project = Path(arguments.project).resolve()
    work_dir = project.parent / "Saved" / "UnrealPythonHotReloadTest"
    script_dir = work_dir / "Scripts"
    shutil.rmtree(work_dir, ignore_errors=True)
    script_dir.mkdir(parents=True)
    shutil.copy(Path(__file__).resolve().parent / "hotreload_engine_test" / "ue_site.py", script_dir / "ue_site.py")

    command = [
        arguments.editor,
        str(project),
        "-game",
        "-nullrhi",
        "-unattended",
        "-nosplash",
        "-nosound",
        # The script path is relative to the project directory.
        f"-ini:Game:[UnrealPython]:ScriptPath={script_dir.relative_to(project.parent).as_posix()}",
        f"-abslog={work_dir / 'engine.log'}",
    ]
    try:
        subprocess.run(command, timeout=arguments.timeout, check=False)
    except subprocess.TimeoutExpired:
        print(f"The session did not finish within {arguments.timeout:.0f} seconds and was stopped.")

    result_path = work_dir / "result.txt"
    result = result_path.read_text(encoding="utf-8") if result_path.is_file() else ""
    print(result or f"The test wrote no result; see {work_dir / 'engine.log'}.")
    return 0 if "DONE failures=0" in result else 1


if __name__ == "__main__":
    sys.exit(main())
