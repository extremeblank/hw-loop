"""hwloop — a CLI where every agent can actually touch the project.

Agents get real tools (read/write/edit/grep/shell/git) scoped to the target repo,
with the golden testbench and the goal contract locked so they cannot fake a pass.
"""

from __future__ import annotations

from hwloop.config import Config, load_config

__all__ = ["Config", "load_config"]
