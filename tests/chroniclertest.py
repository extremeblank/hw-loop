"""Focused tests for the chronicler: the agent that writes down what the implementer did.

Two run-loop cases with a stubbed chat (no network, no real LLM):

  A. a well-behaved chronicler records the implementer's write in notes.md and the
     cycle is NOT cut short
  B. a chronicler that repeats the same phrase is caught by the repetition guard and
     the cycle is cut short AT the chronicler (not silently accepted)

Plus static checks: the chronicler sits right after the implementer in PIPELINE and
can write notes.md (update_notes) but never rtl/ (write_file/edit_file are absent).
"""
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import llm_client
from hwloop import agent_runtime, git_ops
from hwloop.config import load_config
from hwloop.console import Dashboard
from hwloop.journal import Chronicle
from hwloop.orchestrator import PIPELINE, run_loop, seed_target_repo

IMPLEMENTER_SRC = "module ddr4_ctrl;\n  logic [15:0] cnt;\nendmodule\n"


def sh(*args, cwd=None):
    return subprocess.run(list(args), cwd=cwd, text=True, capture_output=True,
                          timeout=180, check=False)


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
    seed_target_repo(cfg, Chronicle(repo / "LOOP_JOURNAL.md"))
    git_ops.commit_local(cfg, "hw-loop: harness + starting module")
    sh("git", "push", "-q", "-u", "origin", "main", cwd=repo)
    return cfg, repo


def role_of(messages):
    system = str(messages[0].get("content", "")) if messages else ""
    match = re.match(r"You are the (\w+) in a hardware agent loop", system)
    return match.group(1) if match else "unknown"


def make_stub(chronicler_mode: str):
    """chronicler_mode: 'good' records the implementer; 'repeat' stalls on the same phrase."""
    seen: dict[str, int] = {}
    notes_seen: dict[str, bool] = {}

    def fake(messages, tools=None, max_tokens=0, temperature=0.2, model=None, retries=3):
        role = role_of(messages)
        seen[role] = seen.get(role, 0) + 1
        i = seen[role]
        user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        if "SHARED NOTES" in user_text:
            notes_seen[role] = True

        if role == "implementer":
            return (f"implementer pass {i}: writing the controller",
                    [{"id": f"i{i}", "name": "write_file",
                      "arguments": {"path": "rtl/ddr4_ctrl.sv", "content": IMPLEMENTER_SRC}}])
        if role == "chronicler":
            if chronicler_mode == "repeat":
                return "I will write down the implementer's changes now", []
            return (f"chronicler pass {i}: recording the implementer's change",
                    [{"id": f"c{i}", "name": "update_notes",
                      "arguments": {"text": f"CHRONICLE: implementer wrote rtl/ddr4_ctrl.sv "
                                              f"(cnt widened to 16 bits) - record {i}"}}])
        if i == 1:
            return (f"{role} pass {i}: inspecting the controller",
                    [{"id": f"{role}{i}", "name": "read_file",
                      "arguments": {"path": "rtl/ddr4_ctrl.sv", "start_line": 1, "end_line": 20}}])
        return f"{role} pass {i}: nothing further to change, reporting status", []

    return fake, notes_seen


def main():
    checks = []

    def check(name, ok, note=""):
        checks.append((name, bool(ok), note))

    # static: pipeline order + tool scope
    check("the chronicler records the design delta near the end of the pipeline",
          PIPELINE.index("chronicler") > PIPELINE.index("implementer")
          and PIPELINE.index("chronicler") > PIPELINE.index("sim_debugger")
          and PIPELINE.index("chronicler") == PIPELINE.index("verifier") - 1,
          f"pipeline={PIPELINE}")
    from hwloop.roster import ROSTER

    tools = ROSTER["chronicler"].tools
    check("the chronicler writes notes.md but never rtl/",
          "update_notes" in tools and "write_file" not in tools and "edit_file" not in tools, "")

    # Case A: well-behaved chronicler records the implementer; the cycle is not restarted
    cfg_a, repo_a = make_repo("chronicle")
    stub_a, notes_seen_a = make_stub("good")
    agent_runtime.chat = stub_a
    llm_client.chat = stub_a
    journal_a = Chronicle(cfg_a.journal_path)
    rep_a = run_loop(cfg_a, journal_a, ui=Dashboard(PIPELINE, enabled=False, chatter=False))
    journal_a_text = journal_a.read_all()
    notes_a = (repo_a / "notes.md").read_text(encoding="utf-8") if (repo_a / "notes.md").exists() else ""
    check("a well-behaved chronicler does not restart the cycle",
          "CYCLE RESTART" not in journal_a_text and "restarted at chronicler" not in journal_a_text,
          f"reason={rep_a.reason}")
    check("the chronicler recorded the implementer's write in notes.md",
          "CHRONICLE: implementer wrote rtl/ddr4_ctrl.sv" in notes_a
          and "cnt widened to 16 bits" in notes_a, "")
    check("the chronicler saw the shared notes in its prompt", notes_seen_a.get("chronicler") is True, "")

    # Case B: a repeating chronicler is caught; the cycle is cut short AT the chronicler
    cfg_b, _repo_b = make_repo("chronicle-repeat")
    stub_b, _notes_seen_b = make_stub("repeat")
    agent_runtime.chat = stub_b
    llm_client.chat = stub_b
    journal_b = Chronicle(cfg_b.journal_path)
    rep_b = run_loop(cfg_b, journal_b, ui=Dashboard(PIPELINE, enabled=False, chatter=False))
    journal_b_text = journal_b.read_all()
    check("a repeating chronicler restarts the cycle",
          "CYCLE RESTART" in journal_b_text and "[chronicler]" in journal_b_text,
          f"reason={rep_b.reason}")

    print("chronicler tests")
    failed = 0
    for name, ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note}" if note else ""))
        failed += 0 if ok else 1
    print("ALL OK" if not failed else f"{failed} FAILURES")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
