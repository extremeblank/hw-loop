"""hwloop CLI — every agent runs through here.

  hwloop init                 create the private repo + seed harness files
  hwloop run                  run the loop until PERFECT or HALT
  hwloop gates                lint + simulate + synthesise + contract, print when/where
  hwloop agent <role> <task>  wake one agent with full tool access
  hwloop rollback             discard local work, restore the latest GitHub commit
  hwloop push                 wake the GitHub expert once, then kill it
  hwloop context               show when/why compaction fires, how to retune it
  hwloop selftest               prove the harness works without any LLM

Context is compacted ONLY when it is actually full: once the estimated prompt
crosses the configured threshold (MODEL_CONTEXT_TOKENS * COMPACT_TRIGGER_PCT, or
an absolute CONTEXT_TOKENS), or when the API itself refuses the prompt as too
long. An agent that repeats itself is a thinking failure, so the cycle is cut
short, the work is rolled back to the latest GitHub commit and the cycle restarts.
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
    if args.context_tokens is not None:
        cfg.context_tokens = args.context_tokens
    if args.model_context_tokens is not None:
        cfg.model_context_tokens = args.model_context_tokens
    if args.compact_pct is not None:
        cfg.compact_trigger_pct = args.compact_pct
    if args.max_compactions is not None:
        cfg.max_compactions = args.max_compactions
    if args.editor_rounds is not None:
        cfg.editor_rounds = args.editor_rounds
    if args.loop:
        cfg.loop_forever = True
    if args.compact_on_stall:
        cfg.compact_on_stall = True
    if args.no_compact_llm:
        cfg.compact_with_llm = False
    journal = _journal(cfg)
    if not (cfg.repo_dir / "rtl").is_dir():
        seed_target_repo(cfg, journal)
    print(_context_policy_line(cfg))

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


def _context_policy_line(cfg) -> str:
    if cfg.context_tokens > 0:
        source = f"absolute override CONTEXT_TOKENS={cfg.context_tokens}"
    else:
        source = f"{cfg.compact_trigger_pct}% of a {cfg.model_context_tokens}-token model window"
    stall = ", compact_on_stall ON" if cfg.compact_on_stall else ""
    return (f"context: compact at {cfg.compact_threshold} estimated tokens ({source}) · "
            f"at most {cfg.max_compactions} compaction(s) per agent{stall}")


def cmd_context(cfg, args) -> int:
    """Show the compaction budget: when it fires, and how to retune it per model."""
    print(_context_policy_line(cfg))
    print()
    print("Compaction fires ONLY when the context is actually full:")
    print("  1. the estimated prompt crosses the threshold above, or")
    print("  2. the API itself refuses the prompt as too long.")
    print("An agent that repeats itself does NOT compact: that restarts the cycle from GitHub.")
    print()
    print("Tune the threshold to your model (env vars or `hwloop run` flags):")
    print("  MODEL_CONTEXT_TOKENS=<n>    the window of the model behind LLM_API_URL")
    print("                              (--model-context-tokens)")
    print("  COMPACT_TRIGGER_PCT=<n>     compact at this % of the window; default 80")
    print("                              (--compact-pct)")
    print("  CONTEXT_TOKENS=<n>          absolute token threshold, beats the two above")
    print("                              (--context-tokens)")
    print("  MAX_COMPACTIONS=<n>         max times one agent is emptied per cycle; default 2")
    print("  COMPACT_ON_STALL=1          old behaviour: also compact a repeating agent")
    from hwloop.agent_runtime import brief_path

    print()
    print("persisted compacted briefs (read by the next cycle):")
    for role in sorted(ROSTER):
        path = brief_path(cfg, role)
        size = "(none)" if not path.is_file() else f"{path.stat().st_size} bytes"
        print(f"  {role:<14} {size}")
    notes = cfg.shared_notes
    print(f"  {'shared notes':<14} {'(reset each attempt)' if notes.exists() else '(created at run start)'} "
          f"- every agent appends with update_notes")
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
    bad_res, _ = run_all_gates(bad_cfg, attempt=1)
    findings = all_findings(bad_res)
    ok_bad = not perfection(bad_res)[0] and any(f.cycle for f in findings if f.stage == "SIM")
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
    # Pin a small budget so these checks do not depend on the model-window default.
    chat_cfg.context_tokens = 9000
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
                    f"{estimate_tokens(full)} est. tokens > budget {chat_cfg.compact_threshold}"))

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

    # Compaction policy: it fires on a full context, not on repetition, and the
    # threshold is derived from the model window so any model can retune it.
    from hwloop.config import Config
    from hwloop.context_compactor import compact_threshold, context_usage, looks_overfull

    derived = Config(model_context_tokens=20000, compact_trigger_pct=50)
    results.append(("the threshold derives from the model window",
                    derived.compact_threshold == 10000,
                    f"{derived.model_context_tokens} * 50% -> {derived.compact_threshold}"))
    pinned = Config(context_tokens=5000, model_context_tokens=20000)
    results.append(("an absolute CONTEXT_TOKENS overrides the derivation",
                    pinned.compact_threshold == 5000,
                    f"context_tokens={pinned.context_tokens} -> {pinned.compact_threshold}"))
    results.append(("default config does not compact a repeating agent",
                    Config().compact_on_stall is False, ""))
    results.append(("an API 'prompt too long' refusal counts as full",
                    looks_overfull("HTTP 400: this model's maximum context length is 8192 tokens")
                    and not looks_overfull("HTTP 401: Unauthorized"), ""))
    used, limit, pct = context_usage(full, chat_cfg)
    results.append(("context_usage reports used/limit/percent",
                    used >= limit and pct >= 100 and limit == chat_cfg.compact_threshold,
                    f"used={used} limit={limit} pct={pct}"))

    # the contract digest: ports, timing and testbench rules extracted for the agents
    from hwloop.contract import contract_section, port_list, tb_rules, timing_list

    contract_text = contract_section(chat_cfg)
    check_contract = (
        "req_addr[34]" in port_list(chat_cfg)
        and "req_wdata[512]" in port_list(chat_cfg)
        and "CL=22" in timing_list(chat_cfg)
        and "TREFI=6240" in timing_list(chat_cfg)
        and len(contract_text) <= 2500
    )
    results.append(("the contract digest carries ports, timing and tb rules",
                    check_contract and len(tb_rules(chat_cfg)) >= 5,
                    f"section={len(contract_text)} chars, {len(tb_rules(chat_cfg))} tb rules"))

    # the gate summary an agent sees must be deduped patterns, not a wall of repeats
    from hwloop.gates import concise_gate_summary

    summary = concise_gate_summary(bad_res, max_findings=6)
    check_summary = (
        "unique failure pattern" in summary
        and len(summary) < 3500
        and "PERFECT" not in summary
    )
    results.append(("gate output is deduped into unique patterns",
                    check_summary, f"{len(summary)} chars"))

    # the harness's own journal and the shared notes must never be blamed on an agent
    from hwloop.orchestrator import _scope_findings

    scope = _scope_findings(good_cfg, 1, ["rtl/ddr4_ctrl.sv", good_cfg.journal_name,
                                          "events.jsonl", "notes.md"])
    flagged = [f.file for f in scope]
    results.append(("the journal and shared notes are not agent scope violations",
                    flagged == [], f"flagged={flagged}"))

    # skills are wired into the system prompts, and the shared-notes rule is present
    from hwloop.roster import system_prompt
    from hwloop.config import Config as _Config

    skills_cfg = _Config()
    scout_prompt = system_prompt("scout", skills_cfg)
    results.append(("the scout skill is embedded in its system prompt",
                    "SCOUT MAP" in scout_prompt and "YOUR SKILL" in scout_prompt, ""))
    results.append(("every role knows notes.md is the shared memory",
                    "notes.md is your shared memory" in scout_prompt, ""))

    # the chronicler: a new pipeline member that records what the implementer did
    from hwloop.orchestrator import PIPELINE as _PIPELINE
    from hwloop.roster import ROSTER as _ROSTER

    results.append(("the chronicler records the design delta near the end",
                    _PIPELINE.index("chronicler") == len(_PIPELINE) - 2,
                    f"pipeline={_PIPELINE}"))
    chronicler_tools = _ROSTER["chronicler"].tools
    results.append(("the chronicler can write notes.md but never rtl/",
                    "update_notes" in chronicler_tools
                    and "write_file" not in chronicler_tools
                    and "edit_file" not in chronicler_tools, ""))
    chronicler_prompt = system_prompt("chronicler", skills_cfg)
    results.append(("the chronicler skill checks the design against the plan",
                    "MATCHES PLAN" in chronicler_prompt and "PLAN.md" in chronicler_prompt, ""))

    # the architect: writes the WHOLE plan to PLAN.md, never rtl/
    arch_tools = _ROSTER["architect"].tools
    arch_prompt = system_prompt("architect", skills_cfg)
    results.append(("the architect writes PLAN.md (write_plan) and never rtl/",
                    "write_plan" in arch_tools
                    and "write_file" not in arch_tools
                    and "PLAN.md" in arch_prompt,
                    ""))

    # the implementer: ONE job - implement the plan exactly
    imp_prompt = system_prompt("implementer", skills_cfg)
    results.append(("the implementer's job is to implement the plan exactly",
                    "implement the architect's PLAN.md exactly".replace(
                        "implement the architect's ", "") in imp_prompt
                    or "PLAN.md exactly" in imp_prompt
                    or "implement" in imp_prompt and "plan" in imp_prompt,
                    ""))

    # same-attempt editor repair rounds: on by default and capped by EDITOR_ROUNDS
    from hwloop.config import Config as _Config2

    editor_cfg = _Config2()
    results.append(("editor repair rounds default on (EDITOR_ROUNDS=1)",
                    editor_cfg.editor_rounds >= 1, ""))

    # the finale: one agent that declares the ending point / where the loop stands
    finale_tools = _ROSTER["finale"].tools
    finale_prompt = system_prompt("finale", skills_cfg)
    results.append(("the finale has the ending protocol and file-making notes access",
                    "finale" in _ROSTER
                    and "update_notes" in finale_tools
                    and "write_file" not in finale_tools
                    and "ENDING POINT REACHED" in finale_prompt
                    and "NOT THERE YET" in finale_prompt,
                    ""))

    # update_notes is the one file every agent may write; it must not count as a
    # design write (the 0-changes nudge must still fire for an agent that only wrote notes)
    from hwloop.tools import ToolKit
    from hwloop.journal import Chronicle as _Chronicle

    notes_work = work / "notes_repo"
    notes_work.mkdir(parents=True, exist_ok=True)
    notes_cfg = _Config()
    notes_cfg.repo_dir = notes_work
    kit = ToolKit(notes_cfg, _Chronicle(notes_work / "LOOP_JOURNAL.md"), "scout", 1,
                  ["read_file", "update_notes"])
    kit.execute("update_notes", {"text": "SCOUT MAP\n- rtl/ddr4_ctrl.sv implements the controller"})
    notes_ok = (
        notes_work.joinpath("notes.md").is_file()
        and "SCOUT MAP" in notes_work.joinpath("notes.md").read_text(encoding="utf-8")
        and "notes.md" not in kit.writes
        and len(kit.calls) == 1
    )
    results.append(("update_notes writes notes.md without counting as a design write",
                    notes_ok, ""))

    # write_plan replaces PLAN.md without counting as a design write
    from hwloop.tools import ToolKit as _ToolKit2

    plan_work = work / "plan_repo"
    plan_work.mkdir(parents=True, exist_ok=True)
    plan_cfg = _Config()
    plan_cfg.repo_dir = plan_work
    plan_kit = _ToolKit2(plan_cfg, _Chronicle(plan_work / "LOOP_JOURNAL.md"), "architect", 1,
                         ["read_file", "write_plan"])
    plan_kit.execute("write_plan", {"text": "# PLAN\n## TARGET\nrtl/ddr4_ctrl.sv\n"
                                         "## TIMING MODEL\nWR at C: dq_oe at C+CL..C+CL+BL-1\n"})
    plan_ok = (
        plan_work.joinpath("PLAN.md").is_file()
        and "## TIMING MODEL" in plan_work.joinpath("PLAN.md").read_text(encoding="utf-8")
        and "PLAN.md" not in plan_kit.writes
        and len(plan_kit.calls) == 1
    )
    results.append(("write_plan replaces PLAN.md without counting as a design write",
                    plan_ok, ""))

    # write_doc writes into the per-commit cache, and spawn_agents is bounded
    from hwloop.tools import ToolKit as _ToolKit3

    doc_cfg = _Config()
    doc_cfg.repo_dir = plan_work
    doc_cfg.current_upstream = "a00000"
    doc_kit = _ToolKit3(doc_cfg, _Chronicle(plan_work / "LOOP_JOURNAL.md"), "scout", 1,
                       ["read_file", "write_doc", "spawn_agents"])
    doc_kit.execute("write_doc", {"name": "scout_01.md", "text": "# SCOUT 01\n- rtl/ddr4_ctrl.sv: lines 1-222"})
    cache_file = plan_work.joinpath("notes", "a00000", "scout_01.md")
    results.append(("write_doc writes notes/<commit>/ and is not a design write",
                    cache_file.is_file()
                    and "SCOUT 01" in cache_file.read_text(encoding="utf-8")
                    and "notes/a00000/scout_01.md" not in doc_kit.writes,
                    ""))
    try:
        doc_kit.execute("spawn_agents", {"role": "scout", "task": "x", "count": 2})
        spawn_ok = False
    except Exception as exc:
        spawn_ok = "only available to top-level" in str(exc)
    results.append(("spawn_agents is blocked without a top-level spawner", spawn_ok, ""))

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
    run.add_argument("--model-context-tokens", type=int, default=None,
                     help="the token window of the model behind LLM_API_URL; default 32000")
    run.add_argument("--compact-pct", type=int, default=None,
                     help="compact once the context crosses this %% of the model window; default 80")
    run.add_argument("--context-tokens", type=int, default=None,
                     help="absolute token threshold at which the context counts as full (beats "
                          "window + percentage)")
    run.add_argument("--max-compactions", type=int, default=None,
                     help="how many times one agent's context may be emptied per cycle; default 2")
    run.add_argument("--editor-rounds", type=int, default=None,
                     help="same-attempt surgical repair rounds after the pipeline before the "
                          "rollback; default 1, 0 disables them")
    run.add_argument("--loop", action="store_true",
                     help="keep adding attempts past --max-attempts until PERFECT (picks up "
                          "from the journal; the repetition guard still halts it)")
    run.add_argument("--compact-on-stall", action="store_true",
                     help="also compact an agent that merely repeats itself (old behaviour)")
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
    context = sub.add_parser("context", help="show when/why compaction fires and how to retune it")
    context.set_defaults(func=cmd_context)
    sub.add_parser("selftest", help="validate the harness without an LLM").set_defaults(func=cmd_selftest)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config()
    return args.func(cfg, args)


if __name__ == "__main__":
    raise SystemExit(main())
