"""Install RimWorld Harness in one step: python install.py

Gets RLE 0.7.4 next to this file, applies our patch to it, makes its Python environment and installs what the app needs.
Run it again after updating this repository: it puts the new patch in place of the old one. It only touches the RLE
folder; your settings in data/ stay as they are.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import venv
from pathlib import Path

HERE = Path(__file__).resolve().parent
RLE = HERE / "RLE"
TAG = "rimworld-learning-environment-v0.7.4"
URL = "https://github.com/AppSprout-dev/RLE"
PATCH = HERE / "patches" / "rle-0.7.4.patch"
APPLIED = RLE / ".rimharness.patch"  # the patch that is in RLE now, to take it out when a new one comes
PYTHON = RLE / ".venv" / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def step(text: str) -> None:
    print(f"- {text}", flush=True)


def stop(text: str) -> None:
    print(f"\n{text}", file=sys.stderr)
    sys.exit(1)


def git(*args: str, check: bool = True) -> bool:
    done = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and done.returncode:
        stop(f"git {' '.join(args)} failed:\n{done.stderr.strip()}")
    return done.returncode == 0


def patched() -> None:
    """RLE with the patch of this version of the harness, whatever was there before."""
    patch, rel = str(PATCH), ["-C", str(RLE), "apply"]
    if APPLIED.exists():
        if APPLIED.read_bytes() == PATCH.read_bytes():
            step("RLE already has this patch")
            return
        if not git(*rel, "--reverse", "--check", str(APPLIED), check=False):
            stop(f"RLE was changed by hand, so the old patch cannot be taken out. Move the folder {RLE} away and run this again.")
        git(*rel, "--reverse", str(APPLIED))
        step("took the old patch out of RLE")
    elif git(*rel, "--reverse", "--check", patch, check=False):
        shutil.copyfile(PATCH, APPLIED)
        step("RLE already has this patch")
        return
    if not git(*rel, "--check", patch, check=False):
        stop(f"The patch does not apply to {RLE}: it is not a clean RLE 0.7.4. Move that folder away and run this again.")
    git(*rel, patch)
    shutil.copyfile(PATCH, APPLIED)
    step("applied the patch to RLE")


def main() -> None:
    if sys.version_info < (3, 14):
        stop(f"RLE needs Python 3.14 or newer; this is {sys.version.split()[0]}. Get it from https://www.python.org/downloads/ "
             "and run this again with it.")
    if not shutil.which("git"):
        stop("git is needed to get RLE. Get it from https://git-scm.com/downloads and run this again.")
    if not RLE.exists():
        step(f"getting RLE 0.7.4 from {URL}")
        git("clone", "-q", "--depth", "1", "--branch", TAG, URL, str(RLE))
    patched()
    if not PYTHON.exists():
        step("making the Python environment in RLE/.venv")
        venv.create(RLE / ".venv", with_pip=True)
    step("installing RLE, the model client and the screen (a few minutes the first time)")
    done = subprocess.run([str(PYTHON), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-e",
                           f"{RLE}[felix,openai]", "textual", "pytest"])
    if done.returncode:
        stop("pip could not install everything: see the lines above.")
    start = "rimworld-harness.cmd" if sys.platform == "win32" else "./rimworld-harness.sh"
    print(f"\nDone. Open RimWorld and start the harness with {start}")


if __name__ == "__main__":
    main()
