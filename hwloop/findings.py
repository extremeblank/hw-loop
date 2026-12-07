"""Structured failure records: every gate must say WHEN and WHERE it failed.

An agent that is told "it failed" will guess. An agent that is told
`rtl/ddr4_ctrl.sv:42` failed `at cycle 1080` because `col` was `0x3ff` instead of
`0x1ff` will actually fix it. That is the whole point of this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

STAGES = ("LINT", "SIM", "SYNTH", "SCOPE", "GOAL", "TAMPER", "BUILD", "RUNTIME", "LOOP", "GIT")


@dataclass
class Finding:
    stage: str
    message: str
    attempt: int = 0
    severity: str = "ERROR"
    file: str | None = None
    line: int | None = None
    cycle: int | None = None
    fix_hint: str | None = None
    raw: str | None = None

    @property
    def where(self) -> str:
        if self.file and self.line:
            return f"{self.file}:{self.line}"
        if self.file:
            return self.file
        return "<unknown location>"

    @property
    def when(self) -> str:
        parts = [f"attempt {self.attempt}"]
        if self.cycle is not None:
            parts.append(f"cycle {self.cycle}")
        return " @ ".join(parts)

    @property
    def key(self) -> str:
        return f"{self.stage}|{self.where}|{self.cycle}|{self.message[:160]}"

    def render(self) -> str:
        out = f"[{self.stage}][{self.severity}] {self.where} WHEN {self.when}"
        out += f" :: {self.message}"
        if self.fix_hint:
            out += f" | FIX: {self.fix_hint}"
        return out

    def as_dict(self) -> dict:
        return {
            "stage": self.stage,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "cycle": self.cycle,
            "message": self.message,
            "fix_hint": self.fix_hint,
            "attempt": self.attempt,
        }


def dedupe(findings: list[Finding]) -> list[Finding]:
    seen: set[str] = set()
    out: list[Finding] = []
    for f in findings:
        if f.key in seen:
            continue
        seen.add(f.key)
        out.append(f)
    return out


# ---------------------------------------------------------------- parse helpers

_VERILATOR_LOC = re.compile(r"^(?P<file>[^\s:]+(?:\.[a-zA-Z]+)?):(?P<line>\d+)(?::(?P<col>\d+))?:")
_CYCLE = re.compile(r"cycle\s*=?\s*(\d+)")


def _first_cycle(text: str) -> int | None:
    m = _CYCLE.search(text)
    return int(m.group(1)) if m else None


def from_verilator(text: str, attempt: int, default_file: str | None = None) -> list[Finding]:
    """Parse verilator lint/build diagnostics, keeping file:line for each."""
    findings: list[Finding] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not (line.startswith("%Error") or line.startswith("%Warning") or "Error:" in line):
            continue
        severity = "WARN" if line.startswith("%Warning") else "ERROR"
        body = line.lstrip("%").strip()
        m = _VERILATOR_LOC.search(body)
        file, lineno = default_file, None
        if m:
            file = m.group("file")
            lineno = int(m.group("line"))
        findings.append(
            Finding(
                stage="LINT",
                severity=severity,
                file=file,
                line=lineno,
                attempt=attempt,
                message=body,
                fix_hint=_lint_hint(body),
                raw=line,
            )
        )
    return findings


_LINT_HINTS = (
    (r"WIDTHEXPAND|WIDTHTRUNC", "match the operand widths explicitly with a sized cast"),
    (r"UNOPTFLAT", "break the combinational loop; use a register or restructure the logic"),
    (r"UNUSED", "remove the signal or actually use it"),
    (r"CASEINCOMPLETE", "add a default branch that assigns every output"),
    (r"LATCH", "assign every output in every branch of the always_comb block"),
    (r"PROCASSINIT", "drive the signal only from inside one process"),
    (r"BITWIDTH|UNSIGNED", "use a signed/sized literal consistent with the target width"),
    (r"Assertion failed", "the design violates the checked property; fix the RTL, not the check"),
)


def _lint_hint(body: str) -> str:
    for pattern, hint in _LINT_HINTS:
        if re.search(pattern, body, re.IGNORECASE):
            return hint
    return "fix the exact diagnostic at this location before anything else"


def from_sim(text: str, attempt: int, tb_file: str) -> list[Finding]:
    """Parse golden-testbench failures per goals/ACCEPTANCE_PROTOCOL.md."""
    findings: list[Finding] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[CHECK-FAIL]") or line.startswith("[MODEL-FAIL]"):
            stage = "SIM"
            body = line.split("]", 1)[1].strip()
            cycle = _first_cycle(body)
            dut_file, dut_line = _dut_ref(body)
            findings.append(
                Finding(
                    stage=stage,
                    severity="ERROR",
                    file=dut_file or tb_file,
                    line=dut_line,
                    cycle=cycle,
                    attempt=attempt,
                    message=body,
                    fix_hint="make rtl/ddr4_ctrl.sv satisfy this exact requirement",
                    raw=line,
                )
            )
        elif line.startswith("%Error") or line.startswith("%Warning"):
            findings.extend(from_verilator(line, attempt, default_file=tb_file))
    return findings


_DUT_REF = re.compile(r"\brtl/[\w./-]+\.(?:sv|v)(?::\d+)?")


def _dut_ref(text: str) -> tuple[str | None, int | None]:
    m = _DUT_REF.search(text)
    if not m:
        return None, None
    token = m.group(0)
    if ":" in token:
        path, _, num = token.rpartition(":")
        if num.isdigit():
            return path, int(num)
    return token, None


def from_yosys(text: str, attempt: int) -> list[Finding]:
    findings: list[Finding] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        # Only flag actual latch inference warnings/errors, not pass names.
        if line.startswith("ERROR:") or line.startswith("Warning:"):
            severity = "ERROR" if line.startswith("ERROR:") else "WARN"
            m = _VERILATOR_LOC.search(line)
            findings.append(
                Finding(
                    stage="SYNTH",
                    severity=severity,
                    file=m.group("file") if m else None,
                    line=int(m.group("line")) if m else None,
                    attempt=attempt,
                    message=line,
                    fix_hint=(
                        "eliminate the inferred latch: assign all outputs in all branches"
                        if "latch" in line.lower()
                        else "resolve this synthesis diagnostic in the RTL"
                    ),
                    raw=line,
                )
            )
        elif re.search(r"inferred\s+latch", line, re.IGNORECASE) and not line.startswith("Warning:"):
            findings.append(
                Finding(
                    stage="SYNTH",
                    severity="ERROR",
                    attempt=attempt,
                    message=f"inferred latch reported by yosys: {line}",
                    fix_hint="assign every output in every branch of the combinational block",
                    raw=line,
                )
            )
    return findings


def from_shell(command: str, code: int, output: str, attempt: int) -> list[Finding]:
    findings = from_verilator(output, attempt)
    if findings:
        return findings
    tail = "\n".join(output.splitlines()[-12:]) or "(no output)"
    return [
        Finding(
            stage="RUNTIME",
            attempt=attempt,
            message=f"command `{command}` exited {code}:\n{tail}",
            fix_hint="reproduce the command with hwloop gates and read the exact error",
        )
    ]


def from_goal(items: list[str], attempt: int) -> list[Finding]:
    return [
        Finding(
            stage="GOAL",
            attempt=attempt,
            message=item,
            fix_hint="satisfy goals/DDR4_16GB_3200.md exactly; do not rename the contract",
        )
        for item in items
    ]


# ---------------------------------------------------------------- feedback text


def feedback_text(findings: list[Finding], max_items: int = 12) -> str:
    """The exact text handed to the next agent pass."""
    findings = dedupe(findings)
    if not findings:
        return "(no findings)"
    out: list[str] = [f"{len(findings)} failure(s), most recent first:"]
    for f in findings[:max_items]:
        out.append(f.render())
    return "\n".join(out)


def render_report(findings: list[Finding]) -> str:
    """Human-readable multi-stage report for the journal / CLI output."""
    findings = dedupe(findings)
    if not findings:
        return "no findings"
    buckets: dict[str, list[Finding]] = {}
    for f in findings:
        buckets.setdefault(f.stage, []).append(f)
    out: list[str] = []
    for stage in STAGES:
        if stage in buckets:
            out.append(f"### {stage} ({len(buckets[stage])})")
            out.extend(f.render() for f in buckets[stage])
    return "\n".join(out)
