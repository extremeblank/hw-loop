"""The simulator: builds and runs the design against the golden testbench.

This is the only thing allowed to say whether the hardware *works*. It speaks the
protocol in goals/ACCEPTANCE_PROTOCOL.md and turns every failure into a Finding that
carries file, line and cycle.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from hwloop.findings import Finding, from_sim, from_verilator


@dataclass
class SimResult:
    ok: bool
    checks: int
    failures: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    log: str = ""
    build_ok: bool = True

    def summary(self) -> str:
        if self.ok:
            return f"ACCEPTANCE PASSED ({self.checks} checks)"
        if not self.build_ok:
            return "SIM BUILD FAILED"
        head = self.failures[0] if self.failures else "no ACCEPTANCE line emitted"
        return f"SIM FAILED: {head}"


def _hdl_files(repo: Path) -> list[str]:
    out: list[str] = []
    for pattern in ("rtl/**/*.sv", "rtl/**/*.v", "src/**/*.sv", "src/**/*.v"):
        for p in sorted(repo.glob(pattern)):
            if p.is_file():
                out.append(p.relative_to(repo).as_posix())
    return out


def _tb_files(repo: Path) -> list[str]:
    return [p.relative_to(repo).as_posix() for p in sorted((repo / "tb").rglob("*.sv"))]


def run_acceptance(cfg, attempt: int) -> SimResult:
    if not shutil.which("verilator"):
        return SimResult(
            ok=False,
            checks=0,
            build_ok=False,
            failures=["verilator not installed"],
            findings=[
                Finding(stage="SIM", attempt=attempt,
                        message="verilator is not installed; the simulator gate cannot run",
                        fix_hint="install verilator")
            ],
        )

    rtl = _hdl_files(cfg.repo_dir)
    tbs = _tb_files(cfg.repo_dir)
    if not rtl:
        return SimResult(
            ok=False, checks=0, build_ok=False,
            failures=["no RTL files found under rtl/ or src/"],
            findings=[Finding(stage="SIM", attempt=attempt,
                             message="no RTL under rtl/ or src/ to simulate")],
        )
    if not tbs:
        return SimResult(
            ok=False, checks=0, build_ok=False,
            failures=["no golden testbench found under tb/"],
            findings=[Finding(stage="SIM", attempt=attempt,
                             message="tb/ is empty; the acceptance testbench is missing",
                             fix_hint="run scripts/bootstrap.sh to restore the harness")],
        )

    top = Path(tbs[0]).stem
    cfg.build_dir.mkdir(parents=True, exist_ok=True)
    build_cmd = [
        "verilator", "--binary", "--timing", "--main", "-Wall", "--assert",
        "-j", "4", "--Mdir", str(cfg.build_dir), "-o", "hwloop_sim",
        "--top-module", top,
    ]
    rtl_abs = [str((cfg.repo_dir / f)) for f in rtl]
    tb_abs = [str((cfg.repo_dir / f)) for f in tbs]

    build = subprocess.run(
        build_cmd + rtl_abs + tb_abs,
        cwd=cfg.repo_dir, text=True, capture_output=True, timeout=cfg.sim_timeout_s,
    )
    build_log = f"{build.stdout}\n{build.stderr}"

    if build.returncode != 0:
        findings = from_verilator(build_log, attempt)
        if not findings:
            findings = [Finding(stage="BUILD", attempt=attempt,
                                message="verilator build failed",
                                raw=build_log[-2000:])]
        return SimResult(ok=False, checks=0, build_ok=False,
                         failures=["verilator build failed"],
                         findings=findings, log=build_log)

    binary = cfg.build_dir / "hwloop_sim"
    if not binary.exists():
        return SimResult(ok=False, checks=0, build_ok=False,
                         failures=["sim binary missing"],
                         findings=[Finding(stage="BUILD", attempt=attempt,
                                          message=f"{binary} was not produced")])

    run = subprocess.run(
        [str(binary)], cwd=cfg.repo_dir, text=True, capture_output=True,
        timeout=cfg.sim_timeout_s,
    )
    log = f"{run.stdout}\n{run.stderr}"

    checks = 0
    passed_line = None
    failed_line = None
    for line in log.splitlines():
        if "ACCEPTANCE: PASSED" in line:
            passed_line = line
            digits = "".join(c for c in line.split("checks=")[-1] if c.isdigit())
            checks = int(digits) if digits else 0
        elif "ACCEPTANCE: FAILED" in line:
            failed_line = line

    findings = from_sim(log, attempt, tb_file=tbs[0])
    failures = [f.raw for f in findings if f.raw]

    if failed_line is not None:
        failures.append(failed_line)

    ok = (
        run.returncode == 0
        and passed_line is not None
        and failed_line is None
        and not findings
    )

    if not findings:
        if run.returncode != 0:
            findings.append(Finding(
                stage="SIM", attempt=attempt, file=tbs[0],
                message=f"simulation exited {run.returncode} without a failure line",
                raw=log[-2000:]))
        elif passed_line is None:
            findings.append(Finding(
                stage="SIM", attempt=attempt, file=tbs[0],
                message="testbench printed no ACCEPTANCE line (it hung or was truncated)",
                fix_hint="check for a deadlock in the controller"))

    return SimResult(ok=ok, checks=checks, failures=failures,
                     findings=findings, log=log, build_ok=True)
