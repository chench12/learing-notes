"""Launch the OpenEvolve environment from the existing PyCharm project interpreter."""

from pathlib import Path
import subprocess
import sys


OPENEVOLVE_PYTHON = Path("D:/LC-Opt-runtime/openevolve/Scripts/python.exe")
PROJECT_SOURCE = Path(__file__).resolve().parents[1] / "sustain-lc"


if __name__ == "__main__":
    command = [str(OPENEVOLVE_PYTHON), "-B", "-u", str(PROJECT_SOURCE / "openevolve_cooling.py"), *sys.argv[1:]]
    raise SystemExit(subprocess.run(command, cwd=PROJECT_SOURCE, check=False).returncode)
