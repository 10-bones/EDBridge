"""Entrypoint for standalone PyInstaller builds (edbridge.exe).

Double-clicking edbridge.exe with no arguments auto-bootstraps config.yaml and
opens the Web Studio in the default browser. Passing arguments delegates to the
standard Click CLI (e.g. ``edbridge.exe validate``, ``edbridge.exe trigger``).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from edbridge.interfaces.cli.main import cli


def main() -> None:
    # When frozen, resolve relative config.yaml/data/ next to the executable
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        os.chdir(exe_dir)

    if len(sys.argv) == 1:
        sys.argv.extend(["run", "--open"])

    cli(prog_name="edbridge")


if __name__ == "__main__":
    main()
