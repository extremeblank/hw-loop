"""Validates the context-compaction policy.

  1. a context that is FULL is compacted (the only default trigger)
  2. a repeating agent does NOT compact by default; it is restarted instead
  3. COMPACT_ON_STALL=1 restores the old compact-a-repeating-agent behaviour
  4. the API refusing the prompt as too long triggers compaction too

Runs in .scratch; no network, no real LLM (chat is stubbed).
"""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import llm_client
from hwloop import agent_runtime
from hwloop.config import load_config
from hwloop.journal import Chronicle

WORK = ROOT / ".scratch" / "compactrepo"


def fresh_repo() -> Path:
    if WORK.exists():
        shutil.rmtree(WORK)
    ctx = ROOT / ".scratch" / "compactctx"
    if ctx.exists():
        shutil.rmtree(ctx)
    (WORK / "rtl").mkdir(parents=True)
    (WORK / "tb").mkdir()
    (WORK / "goals").mkdir()
    shutil.copy(ROOT / "templates" / "rtl" / "ddr4_ctrl.sv", WORK / "rtl" / "ddr4_ctrl.sv")
    shutil.copy(ROOT / "templates" / "tb" / "tb_ddr4_ctrl.sv", WORK / "tb")
    shutil.copy(ROOT / "goals" / "goal.json", WORK / "goals" / "goal.json")
    return WORK


def make_stub(mode: str):
    """mode: 'stuck' (repeats), 'filling' (big distinct turns), 'overfull-once'."""
    state = {"n": 0, "raised": False}

    def fake(messages, tools=None, max_tokens=0, temperature=0.2, model=None, retries=3):
        last = str(messages[-1].get("content", "")) if messages else ""
        if "Write the compacted brief now." in last:
            return ("TASK: fix rtl/ddr4_ctrl.sv refresh timing\n"
                    "FILES READ: rtl/ddr4_ctrl.sv\n"
                    "FAILURE: [SIM] rtl/ddr4_ctrl.sv:120 WHEN cycle 1080 col decode wrong\n"
                    "NEXT: change tREFI at rtl/ddr4_ctrl.sv:120"), []
        state["n"] += 1
        if mode == "stuck":
            return "I will fix the refresh interval in the controller", []
        if mode == "overfull-once":
            if not state["raised"]:
                state["raised"] = True
                raise RuntimeError("HTTP 400: this model's maximum context length is 8192 tokens")
        if mode == "filling":
            # Fill hard for the first 5 turns (that is what compacts), then talk short
            # so a single compaction is enough for the rest of the life.
            text = f"Turn {state['n']} of the refresh fix. " + ("padding " * 900 if state["n"] <= 3 else f"checking the refresh counter (step {state['n']})")
            # After the fill turns, read far past EOF so the tool result is empty and
            # the context stays small: one compaction must be enough for the whole life.
            args = {"path": "rtl/ddr4_ctrl.sv",
                    "start_line": (1 + state["n"] * 30) if state["n"] <= 3 else 9900 + state["n"],
                    "end_line": (30 + state["n"] * 30) if state["n"] <= 3 else 9900 + state["n"]}
            return text, [{"id": f"c{state['n']}", "name": "read_file", "arguments": args}]
        return f"Distinct progress statement {state['n']}: rechecked the refresh counter", []

    return fake


def make_cfg(name: str) -> tuple:
    fresh_repo()
    cfg = load_config()
    cfg.repo_dir = WORK
    cfg.scratch_dir = ROOT / ".scratch" / "compactctx"
    cfg.compact_with_llm = False
    cfg.compact_keep_turns = 2
    journal = Chronicle(cfg.scratch_dir / f"journal-{name}.md")
    return cfg, journal


def main():
    checks = []

    def check(name, ok, note=""):
        checks.append((name, bool(ok), note))

    # 1. a full context compacts even though the agent never repeats
    cfg, journal = make_cfg("full")
    cfg.max_compactions = 1
    cfg.max_agent_steps = 30
    cfg.context_tokens = 6000
    stub = make_stub("filling")
    agent_runtime.chat = stub
    llm_client.chat = stub
    out = agent_runtime.run_agent("implementer", cfg, journal, attempt=1,
                                  task="fix the refresh timing in rtl/ddr4_ctrl.sv")
    text = journal.read_all()
    check("a full context compacts without any repetition",
          out.ok and out.compactions == 1 and "CONTEXT COMPACTED" in text,
          f"ok={out.ok} compactions={out.compactions}")

    # 2. a repeating agent does NOT compact by default; the cycle restarts instead
    cfg2, journal2 = make_cfg("nocompact")
    stub2 = make_stub("stuck")
    agent_runtime.chat = stub2
    llm_client.chat = stub2
    out2 = agent_runtime.run_agent("implementer", cfg2, journal2, attempt=1,
                                   task="fix the refresh timing in rtl/ddr4_ctrl.sv")
    text2 = journal2.read_all()
    check("a repeating agent is restarted, not compacted, by default",
          out2.restarted and out2.compactions == 0 and "CONTEXT COMPACTED" not in text2,
          f"restarted={out2.restarted} compactions={out2.compactions}")

    # 3. COMPACT_ON_STALL=1 restores the compact-and-retry behaviour
    cfg3, journal3 = make_cfg("stallcompact")
    cfg3.compact_on_stall = True
    cfg3.compact_lives = 2
    cfg3.compacted_steps = 6
    stub3 = make_stub("stuck")
    agent_runtime.chat = stub3
    llm_client.chat = stub3
    out3 = agent_runtime.run_agent("implementer", cfg3, journal3, attempt=1,
                                   task="fix the refresh timing in rtl/ddr4_ctrl.sv")
    text3 = journal3.read_all()
    check("COMPACT_ON_STALL=1 compacts the repeating agent",
          out3.restarted and out3.compactions == 1 and "CONTEXT COMPACTED" in text3,
          f"restarted={out3.restarted} compactions={out3.compactions}")

    # 4. the API refusing the prompt for length compacts and retries
    cfg4, journal4 = make_cfg("overfull")
    cfg4.max_compactions = 1
    cfg4.max_agent_steps = 8
    stub4 = make_stub("overfull-once")
    agent_runtime.chat = stub4
    llm_client.chat = stub4
    out4 = agent_runtime.run_agent("implementer", cfg4, journal4, attempt=1,
                                   task="fix the refresh timing in rtl/ddr4_ctrl.sv")
    text4 = journal4.read_all()
    check("an API 'too long' refusal compacts once and recovers",
          out4.ok and out4.compactions == 1 and "too long" in text4,
          f"ok={out4.ok} compactions={out4.compactions}")

    print("compaction recovery tests")
    failed = 0
    for name, ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note}" if note else ""))
        failed += 0 if ok else 1
    print("ALL OK" if not failed else f"{failed} FAILURES")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
