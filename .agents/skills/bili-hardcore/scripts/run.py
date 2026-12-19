#!/usr/bin/env python3
"""Run the skill CLI, preferring the repository's .venv when one exists.

Usage:
    python3 scripts/run.py <subcommand> [args...]

This wrapper follows symlinks, so an installed skill symlink still finds the
repository checkout and its .venv. If no .venv is found, it falls back to the
current Python interpreter.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> None:
    script = Path(__file__).resolve()
    cli = script.with_name("bili_cli.py")
    current = Path(sys.executable)

    candidates = []
    for parent in script.parents:
        candidates.extend(
            [
                parent / ".venv" / "bin" / "python",
                parent / ".venv" / "Scripts" / "python.exe",
                parent / "venv" / "bin" / "python",
            ]
        )

    for candidate in candidates:
        try:
            if candidate.exists():
                os.execv(
                    str(candidate),
                    [str(candidate), str(cli), *sys.argv[1:]],
                )
        except OSError:
            continue

    os.execv(str(current), [str(current), str(cli), *sys.argv[1:]])


if __name__ == "__main__":
    main()
