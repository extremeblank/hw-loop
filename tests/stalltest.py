"""Validates the stall -> short cycle -> rollback -> restart path without any LLM."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hwloop import agent_runtime, git_ops, orchestrator
from hwloop.config import load_config
from hwloop.journal import Chronicle

sys.stdout.write("checking git state of target repo\n")
st = git_ops.status(load_config())
sys.stdout.write(f"is_repo={st.is_repo} has_remote={st.has_remote} branch={st.branch} head={st.head} upstream={st.upstream}\n")

mode = {"i": 0}


def fake_chat(messages, tools=None, max_tokens=0, temperature=0.2):
    mode["i"] += 1
    # A textbook stuck agent: same sentence, no tool calls.
    return "I will fix the refresh interval in the controller", []


agent_runtime.chat = fake_chat

cfg = load_config()
cfg.max_attempts = 3
cfg.max_cycle_restarts = 2
journal = Chronicle(cfg.scratch_dir / "stalltest" / "LOOP_JOURNAL.md")

report = orchestrator.run_loop(cfg, journal, task="fix the controller")
print("RUNREPORT:", report.achieved, "|", report.reason, "| attempts:", report.attempts)
print("--- journal ---")
print(journal.read_all())
