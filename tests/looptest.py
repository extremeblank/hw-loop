"""Proves the --loop behaviour: with loop_forever on, the loop keeps starting new
attempts past max_attempts (picking up from the journal) until PERFECT, instead of
halting. Without it, the same config halts after the cap.

No network, no real LLM: the chat call is stubbed. The stub writes a broken RTL on
the first attempt and the reference RTL on the second, so the gates pass exactly
once the loop is allowed to continue.
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import llm_client
from hwloop import agent_runtime, git_ops, orchestrator
from hwloop.config import load_config
from hwloop.console import Dashboard
from hwloop.journal import Chronicle
from hwloop.orchestrator import PIPELINE, run_loop, seed_target_repo

REFERENCE = (ROOT / "tests" / "reference" / "ddr4_ctrl.sv").read_text(encoding="utf-8")
DEFECTIVE = (ROOT / "templates" / "rtl" / "ddr4_ctrl.sv").read_text(encoding="utf-8")


def sh(*args, cwd=None):
    return subprocess.run(list(args), cwd=cwd, text=True, capture_output=True, timeout=180)


def make_repo(tag: str):
    repo = ROOT / ".scratch" / f"{tag}repo"
    mirror = ROOT / ".scratch" / f"{tag}mirror.git"
    ctx = ROOT / ".scratch" / f"{tag}ctx"
    for p in (repo, mirror, ctx):
        if p.exists():
            shutil.rmtree(p)
    repo.mkdir(parents=True)
    sh("git", "init", "-q", "-b", "main", cwd=repo)
    sh("git", "init", "-q", "--bare", str(mirror))
    sh("git", "remote", "add", "origin", str(mirror), cwd=repo)

    cfg = load_config()
    cfg.repo_dir = repo
    cfg.scratch_dir = ctx
    cfg.max_agent_steps = 6
    cfg.compact_lives = 1
    cfg.editor_rounds = 0
    seed_target_repo(cfg, Chronicle(repo / "LOOP_JOURNAL.md"))
    git_ops.commit_local(cfg, "hw-loop: harness + starting module")
    sh("git", "push", "-q", "-u", "origin", "main", cwd=repo)
    return cfg, repo


def role_of(messages):
    system = str(messages[0].get("content", "")) if messages else ""
    m = re.match(r"You are the (\w+) in a hardware agent loop", system)
    return m.group(1) if m else "unknown"


def make_stub():
    """implementer writes the broken RTL until its own 7th write, then the reference RTL."""
    state = {"imp": 0, "other": 0}

    def fake(messages, tools=None, max_tokens=0, temperature=0.2, model=None, retries=3):
        role = role_of(messages)
        if role == "implementer":
            state["imp"] += 1
            content = REFERENCE if state["imp"] >= 7 else DEFECTIVE
            return (f"implementer pass {state['imp']}: writing the controller",
                    [{"id": "i1", "name": "write_file",
                      "arguments": {"path": "rtl/ddr4_ctrl.sv", "content": content}}])
        state["other"] += 1
        return f"{role} reporting status ({state['other']})", []

    return fake


def main():
    checks = []

    def check(name, ok, note=""):
        checks.append((name, bool(ok), note))

    # control: without loop_forever, max_attempts=1 halts (never PERFECT)
    cfg_a, repo_a = make_repo("loopctl")
    cfg_a.max_attempts = 1
    stub_a = make_stub()
    agent_runtime.chat = stub_a
    llm_client.chat = stub_a
    journal_a = Chronicle(cfg_a.journal_path)
    rep_a = run_loop(cfg_a, journal_a, ui=Dashboard(PIPELINE, enabled=False, chatter=False))
    check("without --loop the run halts after max_attempts=1",
          not rep_a.achieved and rep_a.attempts == 1, f"attempts={rep_a.attempts}")

    # with loop_forever, it keeps adding attempts until the second attempt passes
    cfg_b, repo_b = make_repo("looprun")
    cfg_b.max_attempts = 1
    cfg_b.loop_forever = True
    stub_b = make_stub()
    agent_runtime.chat = stub_b
    llm_client.chat = stub_b
    journal_b = Chronicle(cfg_b.journal_path)
    rep_b = run_loop(cfg_b, journal_b, ui=Dashboard(PIPELINE, enabled=False, chatter=False))
    check("with --loop the run adds attempts past the cap until PERFECT",
          rep_b.achieved and rep_b.attempts == 2, f"achieved={rep_b.achieved} attempts={rep_b.attempts}")
    check("the loop-continues step is journaled",
          "loop continues" in journal_b.read_all(), "")

    print("loop tests")
    failed = 0
    for name, ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note}" if note else ""))
        failed += 0 if ok else 1
    print("ALL OK" if not failed else f"{failed} FAILURES")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
