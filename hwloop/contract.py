"""Deterministic contract digest: what the gates require.

The golden testbench and the goal contract are the spec, but they are long and an
agent re-reading them burns its whole context. This module extracts the facts the
harness already knows - the port contract from goal.json, the timing parameters, the
testbench's own failure rules and its cycle convention - into the compact section
that seeds notes.md at the start of every attempt.
"""

from __future__ import annotations

import json
import re

# Parameters the testbench/contract enforce, in the order agents should read them.
TIMING_PARAMS = ("CL", "RCD", "RP", "RAS_MIN", "RC", "RFC", "TREFI", "BL")
# Port name -> width parameter (goal.json required_params) for the contract list.
_PORT_WIDTHS = {
    "req_addr": "ADDR_BITS",
    "req_wdata": "USER_DATA_BITS",
    "rsp_rdata": "USER_DATA_BITS",
    "dq_i": "DQ_BITS",
    "dq_o": "DQ_BITS",
    "bank": "BANK_BITS",
    "bank_group": "BANK_GROUP_BITS",
    "row": "ROW_BITS",
    "col": "COL_BITS",
}

_TB_RULE = re.compile(r'fail_(?:model|sim)\(\s*(?:\$sformatf\()?"([^"]+)"')

# The tb header's cycle convention, copied verbatim so both sides always agree.
CYCLE_CONVENTION = (
    "cyc counts posedges; the model and the stimulus act on the negedge, mid-cycle. "
    "Reading a ddr4_ctrl output at cycle N sees the value the DUT registered at posedge N. "
    "Writing a drive value at cycle N is sampled by the DUT at posedge N+1. "
    "So a CAS registered at cycle C has its write data beat j at cycle C+CL+j, and a read "
    "response must be observable at cycle C+CL+BL."
)


def _goal(cfg) -> dict:
    try:
        return json.loads(cfg.goal_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def port_list(cfg) -> str:
    """The module's exact port contract from goal.json, with widths from the params."""
    data = _goal(cfg)
    params = data.get("required_params", {})
    lines: list[str] = []

    def render(name: str) -> str:
        width = _PORT_WIDTHS.get(name)
        return f"{name}[{params.get(width, '?')}]" if width else name

    ins = ", ".join(render(p) for p in data.get("required_input_ports", []))
    outs = ", ".join(render(p) for p in data.get("required_output_ports", []))
    if ins:
        lines.append(f"input:  {ins}")
    if outs:
        lines.append(f"output: {outs}")
    return "\n".join(lines)


def timing_list(cfg) -> str:
    params = _goal(cfg).get("required_params", {})
    pairs = ", ".join(f"{p}={params.get(p)}" for p in TIMING_PARAMS if p in params)
    return pairs


def tb_rules(cfg, max_rules: int = 14) -> list[str]:
    """The testbench's own failure messages: they ARE the requirements in words."""
    tb = cfg.project_root / "templates" / "tb" / "tb_ddr4_ctrl.sv"
    try:
        text = tb.read_text(encoding="utf-8")
    except OSError:
        return []
    seen: set[str] = set()
    rules: list[str] = []
    for match in _TB_RULE.finditer(text):
        message = " ".join(match.group(1).split())
        if not message or message in seen:
            continue
        seen.add(message)
        rules.append(message)
        if len(rules) >= max_rules:
            break
    return rules


def contract_section(cfg, max_chars: int = 2200) -> str:
    """The notes.md prelude: contract, timing, cycle convention, tb rules.

    Bounded so the SHARED NOTES injection leaves room for the agents' own record.
    """
    parts: list[str] = ["## CONTRACT (from goals/goal.json - do not change these)"]
    ports = port_list(cfg)
    if ports:
        parts.append(ports)
    timing = timing_list(cfg)
    if timing:
        parts.append(f"timing: {timing}")
    parts.append("")
    parts.append(f"## TESTBENCH CYCLE CONVENTION\n{CYCLE_CONVENTION}")
    rules = tb_rules(cfg)
    if rules:
        parts.append("")
        parts.append("## TESTBENCH RULES (the tb fails when these break)")
        parts.extend(f"- {r}" for r in rules)
    section = "\n".join(parts)
    if len(section) > max_chars:
        section = section[: max_chars - 1] + "\n… (truncated; the tb is the full spec)\n"
    return section
