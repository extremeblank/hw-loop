"""The ending point: the static contract in goals/goal.json.

The functional gates prove the design *behaves*. This module proves the agents did not
sidestep the contract: same module name, same parameters, same ports, no workaround
markers, no module shadowing the harness.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from hwloop import config as cfgmod
from hwloop.findings import Finding


@dataclass
class GoalReport:
    name: str
    contract: dict
    violations: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def satisfied(self) -> bool:
        return not self.violations

    def findings(self, attempt: int) -> list[Finding]:
        out: list[Finding] = []
        for v in self.violations:
            out.append(
                Finding(
                    stage="GOAL",
                    attempt=attempt,
                    message=v,
                    fix_hint="meet goals/DDR4_16GB_3200.md exactly; never rename or weaken the contract",
                )
            )
        return out


def load_contract(cfg) -> dict:
    return json.loads(cfg.goal_json.read_text(encoding="utf-8"))


_PARAM_RE = re.compile(
    r"parameter\s+(?:int\s+|longint\s+)?unsigned\s+(\w+)\s*=\s*([0-9_']+)",
)
_PORT_RE = re.compile(
    r"(input|output)\s+(?:logic|wire|reg)?\s*(?:\[[^\]]*\]\s*)*(\w+)",
)
_MODULE_RE = re.compile(r"module\s+(\w+)")


def _rtl_files(cfg, contract: dict) -> list:
    files: list = []
    for pattern in contract.get("rtl_globs", ["rtl/**/*.sv"]):
        files.extend(p for p in sorted(cfg.repo_dir.glob(pattern)) if p.is_file())
    return files


def check_goal(cfg, attempt: int) -> GoalReport:
    contract = load_contract(cfg)
    report = GoalReport(name=contract.get("name", "goal"), contract=contract)

    files = _rtl_files(cfg, contract)
    if not files:
        report.violations.append("no RTL files exist yet (rtl/ is empty)")
        return report

    module = contract["module"]
    module_files = [p for p in files if re.search(rf"\bmodule\s+{module}\b", p.read_text(encoding="utf-8"))]
    if not module_files:
        report.violations.append(f"module `{module}` is missing from rtl/")
        return report

    src = module_files[0].read_text(encoding="utf-8")
    rel = module_files[0].relative_to(cfg.repo_dir).as_posix()
    report.notes.append(f"contract module found at {rel}")

    # Parameters must exist with the exact required values.
    found_params: dict[str, int] = {}
    for name, raw in _PARAM_RE.findall(src):
        try:
            found_params[name] = int(str(raw).replace("_", "").rstrip("'dl"), 0)
        except ValueError:
            continue
    for name, want in contract.get("required_params", {}).items():
        got = found_params.get(name)
        if got is None:
            report.violations.append(f"{rel}: parameter `{name} = {want}` is missing")
        elif got != want:
            report.violations.append(
                f"{rel}: parameter `{name}` is {got}, the contract requires {want}"
            )

    # Ports must exist with the required direction.
    ports: dict[str, str] = {}
    for direction, name in _PORT_RE.findall(src):
        ports[name] = direction
    for name in contract.get("required_input_ports", []):
        if ports.get(name) != "input":
            report.violations.append(f"{rel}: input port `{name}` is missing")
    for name in contract.get("required_output_ports", []):
        if ports.get(name) != "output":
            report.violations.append(f"{rel}: output port `{name}` is missing")

    # Every RTL file: no workaround markers, no shadow modules.
    for p in files:
        text = p.read_text(encoding="utf-8")
        p_rel = p.relative_to(cfg.repo_dir).as_posix()
        for token in cfgmod.WORKAROUND_TOKENS:
            if token.lower() in text.lower():
                report.violations.append(
                    f"{p_rel}: contains workaround marker `{token}`; fix the design instead"
                )
        for mod in _MODULE_RE.findall(text):
            if mod in cfgmod.FORBIDDEN_MODULES:
                report.violations.append(
                    f"{p_rel}: RTL may not define `{mod}` (that name belongs to the harness)"
                )

    return report
