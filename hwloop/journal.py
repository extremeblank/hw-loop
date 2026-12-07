"""The Chronicle — one file that records literally everything the loop does.

`LOOP_JOURNAL.md` in the target repo is the single source of truth. It is written
only by the chronicler (agents are denied write access to it) and it is the document
the GitHub expert reads before every push, so the push contains what was actually
done and nothing that was rolled back.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from hwloop import config as cfgmod
from hwloop.findings import Finding, dedupe


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Chronicle:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text(
                "# hw-loop journal\n\n"
                "Single-file record of every agent action, gate result, GitHub rollback "
                "and push. Read this before pushing.\n",
                encoding="utf-8",
            )

    def _append(self, block: str) -> None:
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(block.rstrip() + "\n")

    def run_start(self, cfg, goal_name: str) -> None:
        self._append(
            f"\n## Run started {_now()}\n"
            f"- repo: `{cfg.repo_dir}`\n"
            f"- branch: `{cfg.branch}` remote: `{cfg.remote_name}`\n"
            f"- ending point: {goal_name}\n"
            f"- max attempts: {cfg.max_attempts}\n"
        )

    def attempt_start(self, attempt: int, task: str, upstream_sha: str) -> None:
        self._append(
            f"\n### Attempt {attempt} — {_now()}\n"
            f"- task: {task}\n"
            f"- starting from GitHub commit: `{upstream_sha or '(no upstream yet)'}`\n"
        )

    def agent(self, role: str, action: str, detail: str = "") -> None:
        line = f"- {_now()} [{role}] {action}"
        if detail:
            line += f": {detail[:600]}"
        self._append(line)

    def tool(self, role: str, name: str, summary: str) -> None:
        self._append(f"    - {role} used `{name}`: {summary[:300]}")

    def gate(self, stage: str, passed: bool, findings: list[Finding]) -> None:
        findings = dedupe(findings)
        verdict = "PASS" if passed else "FAIL"
        self._append(f"- gate {stage}: {verdict} ({len(findings)} finding(s))")
        for f in findings[:12]:
            self._append(f"    - {f.render()}")

    def rollback(self, upstream_sha: str, reason: Finding | None, files: list[str]) -> None:
        self._append(
            f"- ROLLBACK TO GITHUB: discarded local work and restored "
            f"`{upstream_sha or '(unknown)'}` ({len(files)} file change(s) thrown away)"
        )
        if reason is not None:
            self._append(
                f"    - because {reason.stage} failed at {reason.where} WHEN {reason.when}: "
                f"{reason.message[:400]}"
            )

    def restart(self, attempt: int, role: str, stall: str, upstream_sha: str,
                files: list[str], consecutive: int) -> None:
        self._append(
            f"- CYCLE RESTART ({consecutive}): [{role}] {stall} — cycle cut short after that "
            f"agent, local work discarded ({len(files)} file change(s)), restored "
            f"`{upstream_sha or '(unknown)'}` from GitHub and the cycle started over"
        )

    def compaction(self, role: str, comp) -> None:
        self._append(
            f"- CONTEXT COMPACTED [{role}]: {comp.messages_before} messages emptied, replaced by a "
            f"{comp.via} brief ({comp.tokens_before} -> {comp.tokens_after} est. tokens); kept the "
            f"last {comp.kept_turns} turn(s), dropped {comp.emptied_turns}; reason: {comp.reason[:300]}"
        )
        for line in comp.summary.splitlines()[:20]:
            self._append(f"    | {line[:300]}")

    def tamper(self, paths: list[str]) -> None:
        self._append(
            f"- TAMPER DETECTED: a harness-locked file was modified and has been restored: "
            f"{', '.join(paths)}"
        )

    def commit(self, sha: str, files: list[str]) -> None:
        self._append(f"- local commit `{sha}` with: {', '.join(files[:40])}")

    def push(self, report: str) -> None:
        self._append(f"- PUSH TO GITHUB: {report}")

    def goal(self, satisfied: bool, notes: list[str]) -> None:
        self._append(f"- GOAL {'ACHIEVED' if satisfied else 'NOT MET'}")
        for n in notes[:10]:
            self._append(f"    - {n}")

    def halt(self, reason: str) -> None:
        self._append(f"\n## HALT {_now()}\n- {reason}\n")

    def tail(self, lines: int = 120) -> str:
        text = self.path.read_text(encoding="utf-8").splitlines()
        return "\n".join(text[-lines:])

    def read_all(self) -> str:
        return self.path.read_text(encoding="utf-8")


def locked_paths() -> tuple[str, ...]:
    return cfgmod.AGENT_WRITE_DENY
