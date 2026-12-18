"""The gates. Nothing moves forward until every one of them passes.

Each gate returns Findings that say WHEN and WHERE it failed, which is what the next
agent pass is handed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from hwloop.findings import (
    Finding,
    from_goal,
    from_sim,
    from_verilator,
    from_yosys,
)
from hwloop.goal import GoalReport, check_goal
from hwloop.simulator import run_acceptance


@dataclass
class GateResult:
    stage: str
    passed: bool
    findings: list[Finding] = field(default_factory=list)
    log: str = ""

    def brief(self) -> str:
        return f"{self.stage}: {'PASS' if self.passed else 'FAIL'} ({len(self.findings)})"


def _hdl(repo: Path) -> list[str]:
    out: list[str] = []
    for pattern in ("rtl/**/*.sv", "rtl/**/*.v", "src/**/*.sv", "src/**/*.v"):
        out += [p.relative_to(repo).as_posix() for p in sorted(repo.glob(pattern)) if p.is_file()]
    return out


def lint_gate(cfg, attempt: int) -> GateResult:
    files = _hdl(cfg.repo_dir)
    if not files:
        return GateResult("LINT", False,
                          [Finding(stage="LINT", attempt=attempt,
                                   message="no RTL to lint; implement rtl/ddr4_ctrl.sv")])
    if not shutil.which("verilator"):
        return GateResult("LINT", False,
                          [Finding(stage="LINT", attempt=attempt, message="verilator not installed")])
    res = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "--top-module", "ddr4_ctrl", *files],
        cwd=cfg.repo_dir, text=True, capture_output=True, timeout=cfg.lint_timeout_s,
    )
    log = f"{res.stdout}\n{res.stderr}"
    findings = from_verilator(log, attempt)
    # -Wall without -Wno-fatal: any warning is a build error, so zero warnings is mandatory.
    passed = res.returncode == 0 and not findings
    if res.returncode != 0 and not findings:
        findings.append(Finding(stage="LINT", attempt=attempt,
                                message="verilator lint failed without a parseable diagnostic",
                                raw=log[-1500:]))
    return GateResult("LINT", passed, findings, log)


def sim_gate(cfg, attempt: int) -> GateResult:
    result = run_acceptance(cfg, attempt)
    findings = list(result.findings)
    contract_min = 24
    if result.ok and result.checks < contract_min:
        findings.append(Finding(
            stage="SIM", attempt=attempt,
            message=(f"acceptance ran only {result.checks} checks; at least {contract_min} "
                     f"are required, so a vacuous pass is not accepted"),
        ))
    return GateResult("SIM", result.ok and result.checks >= contract_min, findings, result.log)


def synth_gate(cfg, attempt: int) -> GateResult:
    files = _hdl(cfg.repo_dir)
    if not files:
        return GateResult("SYNTH", False,
                          [Finding(stage="SYNTH", attempt=attempt, message="no RTL to synthesise")])
    if not shutil.which("yosys"):
        return GateResult("SYNTH", False,
                          [Finding(stage="SYNTH", attempt=attempt, message="yosys not installed")])
    script = (
        "read_verilog -sv " + " ".join(files) + "; "
        "hierarchy -check -top ddr4_ctrl; proc; opt; fsm; opt; check -assert; stat"
    )
    res = subprocess.run(
        ["yosys", "-p", script], cwd=cfg.repo_dir, text=True, capture_output=True,
        timeout=cfg.synth_timeout_s,
    )
    log = f"{res.stdout}\n{res.stderr}"
    findings = from_yosys(log, attempt)
    if res.returncode != 0 and not findings:
        findings.append(Finding(stage="SYNTH", attempt=attempt,
                                message="yosys failed", raw=log[-1500:]))
    return GateResult("SYNTH", res.returncode == 0 and not findings, findings, log)


def goal_gate(cfg, attempt: int) -> GateResult:
    report: GoalReport = check_goal(cfg, attempt)
    return GateResult("GOAL", report.satisfied, report.findings(attempt),
                      "\n".join(report.notes))


def run_all_gates(cfg, attempt: int) -> tuple[list[GateResult], GoalReport]:
    results = [lint_gate(cfg, attempt), sim_gate(cfg, attempt), synth_gate(cfg, attempt)]
    report = check_goal(cfg, attempt)
    results.append(GateResult("GOAL", report.satisfied, report.findings(attempt),
                              "\n".join(report.notes)))
    return results, report


def all_findings(results: list[GateResult]) -> list[Finding]:
    out: list[Finding] = []
    for r in results:
        out.extend(r.findings)
    return out


def perfection(results: list[GateResult]) -> tuple[bool, list[str]]:
    """PERFECT means every gate passed. There is no 'close enough'."""
    reasons = [r.brief() for r in results if not r.passed]
    return (not reasons, reasons)


def _mask_numbers(text: str) -> str:
    """Replace numbers so near-identical failures (same pattern, different cycle) dedupe."""
    return re.sub(r"\d+", "N", text)


def concise_gate_summary(results: list[GateResult], max_findings: int = 8) -> str:
    """Gate output an agent can act on: one line per stage, then the unique failure
    patterns (cycle numbers kept on the first example), not a wall of repeats."""
    lines = ["  " + "  ".join(r.brief() for r in results)]
    findings = all_findings(results)
    if not findings:
        return "\n".join(lines) + "\nPERFECT: every gate passed"
    seen: dict[str, Finding] = {}
    for f in findings:
        key = f"{f.stage}|{f.where}|{_mask_numbers(f.message)}"
        seen.setdefault(key, f)
    unique = list(seen.values())
    lines.append(f"  {len(unique)} unique failure pattern(s) from {len(findings)} finding(s)")
    for f in unique[:max_findings]:
        lines.append("  " + f.render())
    if len(unique) > max_findings:
        lines.append(f"  … {len(unique) - max_findings} more pattern(s); "
                     f"the journal has the full list")
    return "\n".join(lines)
