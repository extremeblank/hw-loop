"""The GitHub expert: created only when a push is needed, killed immediately after.

It is a separate OS process, so it cannot linger in the loop or keep editing files.
It reads the single journal file first — that is what tells it what the run actually
did — and it refuses to push anything that was not declared perfect.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass

from hwloop import git_ops
from hwloop.journal import Chronicle


@dataclass
class PushReport:
    pushed: bool
    detail: str
    sha: str = ""
    worker_exit: int | None = None


WORKER = r'''
import json, os, subprocess, sys

repo, journal_path, branch, remote = sys.argv[1:5]
journal = open(journal_path, encoding="utf-8").read()

def git(*a):
    return subprocess.run(["git", *a], cwd=repo, text=True, capture_output=True, timeout=180)

# Only push what the journal declares perfect.
if "GOAL ACHIEVED" not in journal and "gate verdict: PERFECT" not in journal:
    print(json.dumps({"pushed": False, "detail": "journal does not declare a perfect run; refusing to push"}))
    sys.exit(0)

diff = git("status", "--porcelain").stdout
changed = [ln[3:].strip().split(" -> ")[-1] for ln in diff.splitlines() if len(ln) >= 4]
# Locked files legitimately move: the harness restores its own pristine copies of
# tb/, goals/, GOAL.md and it writes LOOP_JOURNAL.md. A push is only poisoned when the
# journal records real tampering by an agent.
locked = ("tb/", "goals/", "GOAL.md")
touched_locked = [c for c in changed if c.startswith(locked)]
if touched_locked and "TAMPER DETECTED" in journal:
    print(json.dumps({"pushed": False,
                      "detail": f"journal reports tampering of locked files {touched_locked}; refusing to push"}))
    sys.exit(0)

summary = [ln for ln in journal.splitlines() if ln.startswith("- ") or ln.startswith("### Attempt")]
msg = "hw-loop: perfect run " + " | ".join(summary[-6:])[:400]

git("add", "-A")
c = git("-c", "user.name=hw-loop-github", "-c", "user.email=hw-loop@local", "commit", "-m", msg)
sha = git("rev-parse", "--short", "HEAD").stdout.strip()
p = git("push", "-u", remote, branch)
ok = p.returncode == 0
detail = (p.stderr or p.stdout).strip()[-400:]
if not ok and c.returncode != 0:
    detail = "nothing to commit; " + detail
print(json.dumps({"pushed": ok, "detail": detail, "sha": sha, "changed": changed[:40]}))
'''


class GithubExpert:
    """Context manager: the worker process exists only inside this block."""

    def __init__(self, cfg, journal: Chronicle, timeout_s: int = 180):
        self.cfg = cfg
        self.journal = journal
        self.timeout_s = timeout_s

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._kill()
        return False

    def _kill(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc is None or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            time.sleep(0.3)
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        self.journal.agent("github_expert", "killed", "push agent terminated after use")

    def push(self, perfect: bool) -> PushReport:
        if not perfect:
            self.journal.agent("github_expert", "skipped", "run was not perfect; no push")
            return PushReport(False, "not perfect; push agent never started")

        # Hand the agent the journal: it decides what belongs in the push.
        self.journal.agent("github_expert", "started", "reading LOOP_JOURNAL.md to decide the push")
        script = self.cfg.project_root / ".scratch" / "github_worker.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(WORKER, encoding="utf-8")

        try:
            self._proc = subprocess.Popen(
                [sys.executable, str(script), str(self.cfg.repo_dir),
                 str(self.journal.path), self.cfg.branch, self.cfg.remote_name],
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                preexec_fn=os.setsid,
            )
        except OSError as exc:
            return PushReport(False, f"could not start push agent: {exc}")

        try:
            out, err = self._proc.communicate(timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            self._kill()
            return PushReport(False, "push agent timed out and was killed")

        code = self._proc.returncode
        self._proc = None
        try:
            data = json.loads(out.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return PushReport(False, f"push agent produced no report (exit {code}): {err[-300:]}",
                              worker_exit=code)

        report = PushReport(bool(data.get("pushed")), data.get("detail", ""), data.get("sha", ""), code)
        self.journal.push(f"{report.sha} — {report.detail}" if report.pushed else report.detail)
        return report


def push_after_perfect(cfg, journal: Chronicle) -> PushReport:
    with GithubExpert(cfg, journal) as expert:
        return expert.push(True)
