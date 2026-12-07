"""hwloop CLI — every agent runs through here.

  hwloop init                 create the private repo + seed harness files
  hwloop run                  run the loop until PERFECT or HALT
  hwloop gates                lint + simulate + synthesise + contract, print when/where
  hwloop agent <role> <task>  wake one agent with full tool access
  hwloop rollback             discard local work, restore the latest GitHub commit
  hwloop push                 wake the GitHub expert once, then kill it
  hwloop status               repo/journal/goal summary
  hwloop selftest             prove the harness works without any LLM

A cycle is short by design: if an agent starts repeating the same one or two
phrases (or re-issuing the identical tool call) its context is emptied and replaced
by a compacted brief and it starts again; if that also stalls, the cycle is cut short,
the work is rolled back to the latest GitHub commit and the cycle restarts.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from hwloop import git_ops
from hwloop.config import load_config
from hwloop.findings import dedupe, render_report
from hwloop.gates import all_findings, perfection, run_all_gates
from hwloop.github_expert import push_after_perfect
from hwloop.goal import check_goal
from hwloop.journal import Chronicle
from hwloop.orchestrator import DEFAULT_TASK, run_loop, seed_target_repo
from hwloop.roster import ROSTER


def _journal(cfg) -> Chronicle:
    return Chronicle(cfg.journal_path)


def cmd_init(cfg, args) -> int:
    created, detail = git_ops.create_private_repo(cfg, args.name or cfg.repo_dir.name, args.description)
    print(f"repo: {cfg.repo_dir}")
    print(f"private repo: {'OK' if created else 'NOT LINKED'} — {detail}")
    written = seed_target_repo(cfg, _journal(cfg))
    print(f"seeded: {', '.join(written)}")
    git_ops.commit_local(cfg, "hw-loop: harness + starting module")
    print(f"branch: {cfg.branch}  remote: {cfg.remote_name}")
    return 0


def cmd_run(cfg, args) -> int:
    if args.max_restarts is not None:
        cfg.max_cycle_restarts = args.max_restarts
    if args.repeat_max is not None:
        cfg.repeat_max_repeats = args.repeat_max
    if args.compact_lives is not None:
        cfg.compact_lives = args.compact_lives
    if args.context_tokens is not None:
        cfg.context_tokens = args.context_tokens
    if args.no_compact_llm:
        cfg.compact_with_llm = False
    journal = _journal(cfg)
    if not (cfg.repo_dir / "rtl").is_dir():
        seed_target_repo(cfg, journal)

    from hwloop.console import Dashboard, supports_color
    from hwloop.orchestrator import PIPELINE

    live = not args.no_ui and supports_color(sys.stdout)
    ui = Dashboard(PIPELINE, enabled=live, chatter=not args.quiet)
    if live:
        if ui.curses_mode:
            print("board: live TUI — ↑/↓ select · Enter or 1-9 read an agent · Esc back to list · "
                  "v tools · PgUp/PgDn scroll · q stop")
        ui.start()
    try:
        report = run_loop(cfg, journal, args.task or DEFAULT_TASK, ui=ui)
    except KeyboardInterrupt:
        ui.stop()
        print("\ninterrupted - nothing was committed, so the local work will be rolled back "
              "on the next run")
        return 130
    finally:
        ui.stop()

    if report.achieved:
        print(f"\nGOAL ACHIEVED in {report.attempts} attempt(s)")
        print(f"  {report.reason}  commit {report.sha}")
        print(f"  push: {report.push_detail}")
        return 0
    print(f"\nHALT after {report.attempts} attempt(s): {report.reason}")
    print(f"  full history in {cfg.journal_path}")
    return 1


def cmd_gates(cfg, args) -> int:
    results, _goal = run_all_gates(cfg, attempt=args.attempt)
    for r in results:
        print(r.brief())
    findings = dedupe(all_findings(results))
    if findings:
        print(render_report(findings))
        return 1
    print("PERFECT: every gate passed")
    return 0


def cmd_agent(cfg, args) -> int:
    from hwloop.agent_runtime import run_agent

    journal = _journal(cfg)
    outcome = run_agent(args.role, cfg, journal, attempt=1, task=args.task)
    print(outcome.brief())
    print(outcome.report)
    if outcome.restarted:
        print(f"STUCK: {outcome.stall}")
        print("the cycle would be cut short and restarted from the latest GitHub commit")
    return 0 if outcome.ok else 1


def cmd_rollback(cfg, args) -> int:
    journal = _journal(cfg)
    upstream, discarded = git_ops.rollback_to_latest_github(cfg)
    journal.rollback(upstream, None, discarded)
    print(f"rolled back to {upstream or 'HEAD'}; discarded {len(discarded)} local change(s)")
    return 0


def cmd_push(cfg, args) -> int:
    report = push_after_perfect(cfg, _journal(cfg))
    print(f"pushed={report.pushed} sha={report.sha} {report.detail}")
    return 0 if report.pushed else 1


def cmd_status(cfg, args) -> int:
    st = git_ops.status(cfg)
    print(f"repo={cfg.repo_dir} is_repo={st.is_repo} remote={st.has_remote}")
    print(f"branch={st.branch} head={st.head} upstream={st.upstream or 'none'}")
    print(f"local changes: {len(st.dirty)}")
    for rel in st.dirty[:20]:
        print(f"  {rel}")
    goal = check_goal(cfg, 0)
    print(f"goal contract: {'satisfied' if goal.satisfied else 'violated'}")
    for v in goal.violations[:10]:
        print(f"  - {v}")
    print(f"journal: {cfg.journal_path}")
    return 0


def cmd_selftest(cfg, args) -> int:
    """No LLM: prove the gates catch a bad design and accept a good one."""
    work = cfg.scratch_dir / "selftest"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)

    def materialise(rtl_src: Path) -> None:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        (work / "rtl").mkdir()
        (work / "tb").mkdir()
        (work / "goals").mkdir()
        shutil.copy(rtl_src, work / "rtl" / "ddr4_ctrl.sv")
        shutil.copy(cfg.project_root / "templates" / "tb" / "tb_ddr4_ctrl.sv", work / "tb")
        shutil.copy(cfg.goal_json, work / "goals" / "goal.json")

    results: list[tuple[str, bool, str]] = []

    # bad design must FAIL, with findings that name a place and a cycle
    materialise(cfg.project_root / "templates" / "rtl" / "ddr4_ctrl.sv")
    bad_cfg = _clone_cfg(cfg, work)
    res, _ = run_all_gates(bad_cfg, attempt=1)
    findings = all_findings(res)
    ok_bad = not perfection(res)[0] and any(f.cycle for f in findings if f.stage == "SIM")
    results.append(("seeded module is rejected with when/where findings", ok_bad,
                    f"{len(findings)} findings, {sum(1 for f in findings if f.cycle)} with cycles"))

    # reference design must PASS every gate
    materialise(cfg.project_root / "tests" / "reference" / "ddr4_ctrl.sv")
    good_cfg = _clone_cfg(cfg, work)
    res, goal = run_all_gates(good_cfg, attempt=1)
    ok_good = perfection(res)[0] and goal.satisfied
    results.append(("reference module is accepted as PERFECT", ok_good,
                    "; ".join(r.brief() for r in res)))

    # locked-path enforcement
    from hwloop.tools import ToolKit, ToolError

    kit = ToolKit(good_cfg, Chronicle(work / "LOOP_JOURNAL.md"), "implementer", 1,
                  ["write_file"])
    denied = False
    try:
        kit.execute("write_file", {"path": "tb/tb_ddr4_ctrl.sv", "content": "x"})
    except ToolError:
        denied = True
    results.append(("agents cannot write to tb/", denied, "write to tb/ rejected"))

    escaped = False
    try:
        kit.execute("write_file", {"path": "../outside.txt", "content": "x"})
    except ToolError:
        escaped = True
    results.append(("agents cannot write outside the repo", escaped, "path escape rejected"))

    # repetition guard: a stuck agent must be caught without any LLM at all
    from hwloop.repetition import RepetitionDetector

    stuck = RepetitionDetector(max_repeats=3, max_window=2)
    signal = None
    for _ in range(4):
        signal = stuck.observe_text("I will add the refresh counter. The design looks good.")
        if signal:
            break
    results.append(("repeating one phrase 3x trips the guard", signal is not None,
                    signal.render() if signal else "no signal"))

    single = RepetitionDetector(max_repeats=3, max_window=2)
    signal0 = None
    for _ in range(4):
        signal0 = single.observe_text("The refresh interval is wrong")
        if signal0:
            break
    results.append(("repeating a single phrase 3x trips the guard", signal0 is not None,
                    signal0.render() if signal0 else "no signal"))

    two = RepetitionDetector(max_repeats=3, max_window=2)
    signal2 = None
    for _ in range(4):
        for line in ("Run the gates again.", "The refresh window is too short."):
            signal2 = two.observe_text(line)
        if signal2:
            break
    results.append(("repeating a 2-phrase block 3x trips the guard", signal2 is not None,
                    signal2.render() if signal2 else "no signal"))

    healthy = RepetitionDetector(max_repeats=3, max_window=2)
    fired = False
    for text in ("Reading rtl/ddr4_ctrl.sv.", "Row decode uses 14 bits.",
                 "Editing tREFI to 3.9us.", "Running gates.", "Column burst alignment fixed.",
                 "Now checking the precharge timing.", "Lint reports zero warnings."):
        if healthy.observe_text(text):
            fired = True
    results.append(("varied agent prose does NOT trip the guard", not fired,
                    "no false positive"))

    calls = RepetitionDetector(max_repeats=3, max_window=2)
    call_signal = None
    for _ in range(3):
        call_signal = calls.observe_call("run_gates", {})
    results.append(("identical repeated tool call trips the guard", call_signal is not None,
                    call_signal.render() if call_signal else "no signal"))

    legit = RepetitionDetector(max_repeats=3, max_window=2)
    fired_legit = False
    for _ in range(4):
        if legit.observe_call("run_gates", {}):
            fired_legit = True
        legit.note_progress()  # an edit happened between the runs
    results.append(("re-running gates after an edit is NOT a stall", not fired_legit,
                    "no false positive"))

    # context compaction: an over-full context is emptied and replaced by a brief
    from hwloop.context_compactor import compact, estimate_tokens, needs_compaction

    chat_cfg = _clone_cfg(cfg, work)
    chat_cfg.compact_with_llm = False
    chatter_journal = Chronicle(work / "LOOP_JOURNAL.md")

    def chatter(n: int) -> list[dict]:
        msgs = [
            {"role": "system", "content": "You are the implementer."},
            {"role": "user", "content": "TASK: fix rtl/ddr4_ctrl.sv refresh timing"},
        ]
        for i in range(n):
            msgs.append({"role": "assistant", "content": f"Checking tREFI again ({i}). "
                                                          + "padding " * 400})
            msgs.append({"role": "user", "content": "[tool read_file result]\n" + "line\n" * 500})
        return msgs

    full = chatter(40)
    results.append(("over-full context is detected", needs_compaction(full, chat_cfg),
                    f"{estimate_tokens(full)} est. tokens > budget {chat_cfg.context_tokens}"))

    class _Call:
        def __init__(self, name, arguments, result, ok=True):
            self.name, self.arguments, self.result, self.ok = name, arguments, result, ok

    made_calls = [_Call("read_file", {"path": "rtl/ddr4_ctrl.sv"}, "module ddr4_ctrl (...)"),
                  _Call("edit_file", {"path": "rtl/ddr4_ctrl.sv"}, "TOOL REJECTED: nope", ok=False)]
    comp = compact(chat_cfg, chatter_journal, "implementer", full, made_calls,
                   {"rtl/ddr4_ctrl.sv"}, reason="selftest")
    ok_comp = (comp.messages_after < comp.messages_before
               and comp.tokens_after < comp.tokens_before
               and comp.kept_turns >= 2
               and comp.via == "offline"
               and "TASK: fix rtl/ddr4_ctrl.sv refresh timing" in comp.summary
               and "rtl/ddr4_ctrl.sv" in comp.summary
               and "TOOL REJECTED" in comp.summary)
    results.append(("compaction empties old turns into a when/where brief", ok_comp, comp.brief()))

    small = [{"role": "system", "content": "s"}, {"role": "user", "content": "TASK: t"},
             {"role": "assistant", "content": "short"}, {"role": "user", "content": "r"}]
    results.append(("a small context is left alone", not needs_compaction(small, chat_cfg),
                    f"{estimate_tokens(small)} est. tokens"))

    # the harness's own journal must never be blamed on an agent
    from hwloop.orchestrator import _scope_findings

    scope = _scope_findings(good_cfg, 1, ["rtl/ddr4_ctrl.sv", good_cfg.journal_name,
                                          "events.jsonl", "notes.md"])
    flagged = [f.file for f in scope]
    results.append(("the journal is not an agent scope violation",
                    flagged == ["notes.md"], f"flagged={flagged}"))

    # the repetition guard must not punish an agent that re-edits the same file, which
    # is the normal way to converge on a fix
    from hwloop import agent_runtime

    hits = {"n": 0}

    def same_edit_over_and_over(messages, tools=None, max_tokens=0, temperature=0.2,
                                model=None, retries=3):
        hits["n"] += 1
        return (f"Revision {hits['n']} of the refresh counter narrows the window by one step",
                [{"id": f"w{hits['n']}", "name": "write_file",
                  "arguments": {"path": "rtl/loop_probe.sv",
                                "content": "module loop_probe; endmodule\n"}}])

    real_chat = agent_runtime.chat
    agent_runtime.chat = same_edit_over_and_over
    try:
        looping = agent_runtime.run_agent("implementer", good_cfg,
                                         Chronicle(work / "LOOP_JOURNAL.md"), 1,
                                         "iterate on rtl/loop_probe.sv")
    finally:
        agent_runtime.chat = real_chat
    results.append(("re-editing the same file is NOT a stall", looping.ok and not looping.restarted,
                    (f"{looping.steps} steps, {len(looping.writes)} file(s), "
                     f"restarted={looping.restarted}")))

    print("hwloop selftest")
    failed = 0
    for name, passed, note in results:
        print(f"  [{'PASS' if passed else 'FAIL'}] {name} — {note}")
        failed += 0 if passed else 1
    shutil.rmtree(work, ignore_errors=True)
    return 1 if failed else 0


def _clone_cfg(cfg, repo: Path):
    clone = load_config()
    clone.repo_dir = repo
    clone.branch = cfg.branch
    clone.remote_name = cfg.remote_name
    clone.scratch_dir = cfg.scratch_dir / "selftest"
    return clone


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hwloop", description="hardware agent loop CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    init = sub.add_parser("init", help="create the private repo and seed the harness")
    init.add_argument("--name", default=None)
    init.add_argument("--description", default="DDR4-3200 16 GiB controller agent loop")
    init.set_defaults(func=cmd_init)

    run = sub.add_parser("run", help="run the loop until perfect or halt")
    run.add_argument("--task", default=None)
    run.add_argument("--max-restarts", type=int, default=None,
                     help="how many restarted cycles in a row before the loop gives up")
    run.add_argument("--repeat-max", type=int, default=None,
                     help="how many times the same 1-2 phrases may repeat before the cycle restarts")
    run.add_argument("--compact-lives", type=int, default=None,
                     help="lives per agent: 2 = normal life then one compacted context (default), "
                          "1 = never compact mid-agent")
    run.add_argument("--context-tokens", type=int, default=None,
                     help="token budget before an agent's context is compacted mid-run")
    run.add_argument("--no-compact-llm", action="store_true",
                     help="build the compacted brief offline instead of asking the API")
    run.add_argument("--no-ui", action="store_true",
                     help="plain output: no colors, no key handling")
    run.add_argument("--quiet", action="store_true",
                     help="do not echo what each agent says; only statuses")
    run.set_defaults(func=cmd_run)

    gates = sub.add_parser("gates", help="run every gate and report when/where")
    gates.add_argument("--attempt", type=int, default=1)
    gates.set_defaults(func=cmd_gates)

    agent = sub.add_parser("agent", help="run one agent with full tool access")
    agent.add_argument("role", choices=list(ROSTER))
    agent.add_argument("task")
    agent.set_defaults(func=cmd_agent)

    sub.add_parser("rollback", help="discard local work, restore latest GitHub commit").set_defaults(func=cmd_rollback)
    sub.add_parser("push", help="wake the GitHub expert once").set_defaults(func=cmd_push)
    sub.add_parser("status", help="repo + journal + goal summary").set_defaults(func=cmd_status)
    sub.add_parser("selftest", help="validate the harness without an LLM").set_defaults(func=cmd_selftest)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config()
    return args.func(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
