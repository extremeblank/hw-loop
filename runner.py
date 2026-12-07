#!/usr/bin/env python3
"""Legacy entry point. The real thing is the hwloop CLI: `python3 hwloop_cli.py --help`.

`python3 runner.py` is kept working: it initialises the repo if needed and runs the loop.
"""

from __future__ import annotations

import sys

from hwloop.cli import main


def main_legacy() -> int:
    argv = sys.argv[1:]
    known = {"init", "run", "gates", "agent", "rollback", "push", "status", "selftest"}
    if not argv or argv[0] not in known:
        argv = ["run", *argv]
    return main(argv)


if __name__ == "__main__":
    raise SystemExit(main_legacy())
