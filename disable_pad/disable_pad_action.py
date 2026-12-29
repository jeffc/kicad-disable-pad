#!/usr/bin/env python3
"""KiCad IPC API action entrypoint for Disable Pad."""

from __future__ import annotations

from pathlib import Path
import sys

# Ensure the repository/package parent directory is importable regardless of cwd.
_PACKAGE_PARENT = Path(__file__).resolve().parent.parent
if str(_PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(_PACKAGE_PARENT))

from disable_pad.actions import run_disable_pad  # noqa: E402


if __name__ == "__main__":
    run_disable_pad()
