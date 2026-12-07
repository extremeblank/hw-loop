#!/usr/bin/env python3
"""hwloop — the command line for the hardware agent loop."""

from __future__ import annotations

import sys

from hwloop.cli import main

if __name__ == "__main__":
    sys.exit(main())
