"""End-to-end proof of the whole loop, with the LLM stubbed so it costs no API calls.

RED  : agents change the design but not correctly -> gates fail -> rolled back to the
       remote, and the journal must SURVIVE the rollback (it lives inside the repo).
GREEN: an agent installs the known-good reference RTL -> every gate passes -> PERFECT ->
       commit -> GitHub expert pushes -> GOAL ACHIEVED.

Runs in .scratch only; repos/ddr4_ctrl is never touched.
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

REFERENCE = (ROOT / "tests" / "reference" / "ddr4_ctrl.sv").read_text(encoding="utf-8")
DEFECTIVE = (ROOT / "templates" / "rtl" / "ddr4_ctrl.sv").read_text(encoding="utf-8")
BROKEN = DEFECTIVE + "\nthis is not valid systemverilog\n"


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
    cfg.compacted_steps = 4
    cfg.compact_lives = 1
    cfg.context_tokens = 10_000_000
    seed_target_repo(cfg, Chronicle(repo / "LOOP_JOURNAL.md"))
    git_ops.commit_local(cfg, "hw-loop: harness + starting module")
    sh("git", "push", "-q", "-u", "origin", "main", cwd=repo)
    return cfg, repo


def role_of(messages):
    system = str(messages[0].get("content", "")) if messages else ""
    m = re.match(r"You are the (\w+) in a hardware agent loop", system)
    return m.group(1) if m else "unknown"


def stub(red_only: bool):
    """A stub with real tool-call semantics: it actually changes files via the toolkit."""
    seen: dict[str, int] = {}
    notes_seen: dict[str, bool] = {}
    plan_seen: dict[str, bool] = {}

    def fake(messages, tools=None, max_tokens=0, temperature=0.2, model=None, retries=3):
        role = role_of(messages)
        seen[role] = seen.get(role, 0) + 1
        i = seen[role]
        user_text = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "user")
        if "SHARED NOTES" in user_text:
            notes_seen[role] = True
        if "ARCHITECT PLAN" in user_text:
            plan_seen[role] = True

        if role == "implementer":
            content = BROKEN if red_only else REFERENCE
            return (f"implementer pass {i}: rewriting rtl/ddr4_ctrl.sv",
                    [{"id": f"i{i}", "name": "write_file",
                      "arguments": {"path": "rtl/ddr4_ctrl.sv", "content": content}}])
        if role == "architect":
            # The architect writes the WHOLE plan to PLAN.md.
            return (f"architect pass {i}: writing the complete architecture",
                    [{"id": f"a{i}", "name": "write_plan",
                      "arguments": {"text": f"# PLAN (pass {i})\n\n## TARGET\nrtl/ddr4_ctrl.sv\n\n"
                                              f"## TIMING MODEL\nWR at C: dq_oe at C+CL..C+CL+BL-1\n"
                                              f"## IMPLEMENTATION ORDER\n1. refresh FSM\n2. bank scheduler\n"}}])
        if role == "chronicler":
            # The chronicler records what was built against the plan. Vary the note text so
            # the identical-tool-call guard does not mistake a genuine record for a stall.
            return (f"chronicler pass {i}: recording the design delta",
                    [{"id": f"c{i}", "name": "update_notes",
                      "arguments": {"text": f"CHRONICLE: implementer rewrote rtl/ddr4_ctrl.sv "
                                              f"(write_file) - record {i}"}}])
        if i == 1:
            return (f"{role} pass {i}: inspecting the controller",
                    [{"id": f"{role}{i}", "name": "read_file",
                      "arguments": {"path": "rtl/ddr4_ctrl.sv", "start_line": 1, "end_line": 40}}])
        if i == 2 and role in ("scout", "verifier"):
            # The scout maps, the verifier closes: leave the record.
            return (f"{role} pass {i}: leaving my findings",
                    [{"id": f"{role}{i}", "name": "update_notes",
                      "arguments": {"text": f"{role.upper()} NOTES: line 88 needs tREFI"}}])
        return f"{role} pass {i}: nothing further to change, reporting status", []

    return fake, notes_seen, plan_seen


checks = []


def run(tag: str, red_only: bool, max_attempts: int):
    cfg, repo = make_repo(tag)
    cfg.max_attempts = max_attempts
    s, notes_seen, plan_seen = stub(red_only)
    agent_runtime.chat = s
    llm_client.chat = s
    journal = Chronicle(cfg.journal_path)
    report = run_loop(cfg, journal, ui=Dashboard(PIPELINE, enabled=False, chatter=False))
    return cfg, repo, report, journal.read_all(), notes_seen, plan_seen


# ---------------------------------------------------------------- RED
cfg_r, repo_r, rep_r, journal_r, notes_r, plan_r = run("red", red_only=True, max_attempts=2)
scope_lines = [ln for ln in journal_r.splitlines() if "SCOPE" in ln and "LOOP_JOURNAL" in ln]
remote_after_red = sh("git", "show", "main:rtl/ddr4_ctrl.sv", cwd=repo_r).stdout

checks.append(("red run never claims success", not rep_r.achieved, rep_r.reason))
checks.append(("red run rolled back to the remote", "ROLLBACK TO GITHUB" in journal_r,
               f"{journal_r.count('ROLLBACK TO GITHUB')} record(s)"))
checks.append(("the same-attempt editor repair round is journaled",
               "[editor] repair round 1" in journal_r and "editor used `read_file`" in journal_r,
               ""))
checks.append(("journal survived the rollback (both attempts recorded)",
               "Attempt 1" in journal_r and "Attempt 2" in journal_r
               and "[implementer]" in journal_r,
               f"attempt markers={journal_r.count('Attempt ')}"))
checks.append(("rolled-back work is really gone from the repo",
               BROKEN not in (repo_r / "rtl" / "ddr4_ctrl.sv").read_text()
               and BROKEN not in remote_after_red, ""))
checks.append(("the journal is never blamed on an agent", not scope_lines, scope_lines[:1]))

# ---------------------------------------------------------------- GREEN
cfg_g, repo_g, rep_g, journal_g, notes_g, plan_g = run("green", red_only=False, max_attempts=2)
remote_sha = sh("git", "rev-parse", "--short", "origin/main", cwd=repo_g).stdout.strip()
remote_rtl = sh("git", "show", "main:rtl/ddr4_ctrl.sv", cwd=repo_g).stdout
remote_journal = sh("git", "show", "main:LOOP_JOURNAL.md", cwd=repo_g).stdout

checks.append(("green run reached GOAL ACHIEVED", rep_g.achieved, rep_g.reason))
checks.append(("perfect work was pushed and the remote has it",
               bool(rep_g.push_detail) and remote_sha == rep_g.sha,
               f"local={rep_g.sha} remote={remote_sha}"))
checks.append(("the remote holds the corrected RTL", REFERENCE in remote_rtl, ""))
checks.append(("the journal is published on the remote too", "GOAL ACHIEVED" in remote_journal, ""))

# shared working notes: created per attempt, injected into every agent's prompt
checks.append(("notes.md was created with the attempt header",
               (repo_g / "notes.md").exists()
               and "# hw-loop attempt 1" in (repo_g / "notes.md").read_text(encoding="utf-8"),
               ""))
checks.append(("agents received the shared notes in their prompts",
               all(notes_g.get(role) for role in
                   ("architect", "implementer", "chronicler", "verifier")),
               f"notes_seen={notes_g}"))
checks.append(("scout and verifier left notes via update_notes",
               all(role.upper() + " NOTES: line 88 needs tREFI"
                   in (repo_g / "notes.md").read_text(encoding="utf-8")
                   for role in ("SCOUT", "VERIFIER")),
               ""))
checks.append(("the chronicler ran right after the implementer",
               "[chronicler]" in journal_g, ""))
checks.append(("the chronicler recorded what the implementer did in notes.md",
               "CHRONICLE: implementer rewrote rtl/ddr4_ctrl.sv"
               in (repo_g / "notes.md").read_text(encoding="utf-8"),
               ""))
checks.append(("notes.md was never committed as design work",
               "notes.md" not in sh("git", "ls-files", cwd=repo_g).stdout, ""))
checks.append(("the architect wrote PLAN.md and the implementer saw it",
               (repo_g / "PLAN.md").exists()
               and "## TIMING MODEL" in (repo_g / "PLAN.md").read_text(encoding="utf-8")
               and plan_g.get("implementer") is True,
               f"plan_seen={plan_g}"))
checks.append(("PLAN.md was never committed as design work",
               "PLAN.md" not in sh("git", "ls-files", cwd=repo_g).stdout, ""))
checks.append(("the finale agent declared where the loop stands",
               "[finale] ending statement" in journal_g, ""))

print("=== RESULT ===")
print(f"red  : achieved={rep_r.achieved} attempts={rep_r.attempts} reason={rep_r.reason}")
print(f"green: achieved={rep_g.achieved} attempts={rep_g.attempts} reason={rep_g.reason} "
      f"sha={rep_g.sha}")
print(f"push : {rep_g.push_detail}")

print("\n=== CHECKS ===")
failed = 0
for name, ok, note in checks:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note}" if note else ""))
    failed += 0 if ok else 1

print("\njournal records (red):")
for ln in journal_r.splitlines():
    if ("gate " in ln or "ROLLBACK" in ln or "GOAL" in ln or "Attempt" in ln
            or "COMPACTED" in ln or "CYCLE RESTART" in ln):
        print(f"  {ln.strip()[:150]}")
print("\njournal records (green):")
for ln in journal_g.splitlines():
    if ("gate " in ln or "ROLLBACK" in ln or "PUSH" in ln or "GOAL" in ln
            or "COMPACTED" in ln or "CYCLE RESTART" in ln):
        print(f"  {ln.strip()[:150]}")

print("\nALL OK" if not failed else f"{failed} FAILURES")
sys.exit(1 if failed else 0)
