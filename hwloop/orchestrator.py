"""The loop. Roll back to GitHub, wake the agents, gate everything, push only perfection."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from hwloop import config as cfgmod
from hwloop import git_ops
from hwloop.agent_runtime import run_agent
from hwloop.findings import Finding, dedupe, feedback_text, render_report
from hwloop.gates import all_findings, perfection, run_all_gates
from hwloop.github_expert import push_after_perfect
from hwloop.goal import check_goal
from hwloop.journal import Chronicle
from hwloop.repetition import RepetitionDetector

# One pass per attempt: gather -> plan -> build -> repair -> record -> verify.
# The chronicler records the whole design delta near the end (implementer, build_fixer,
# sim_debugger), so its record is complete before the verifier closes the attempt.
PIPELINE = ["scout", "architect", "implementer", "build_fixer", "sim_debugger",
           "chronicler", "verifier"]

DEFAULT_TASK = (
    "Make rtl/ddr4_ctrl.sv a correct controller for a single-rank 16 GiB DDR4-3200 (CL22) "
    "module so that every gate passes: lint with zero warnings, the golden acceptance "
    "testbench, synthesis with no latches, and the goal contract. "
    "Work as a team through notes.md: append your findings (file:line, cycle, decision) "
    "with update_notes before finishing, and always pick up from what notes.md already "
    "records instead of re-reading the codebase."
)


@dataclass
class AttemptReport:
    attempt: int
    perfect: bool
    gate_findings: list[Finding] = field(default_factory=list)
    scope_findings: list[Finding] = field(default_factory=list)
    tamper_findings: list[Finding] = field(default_factory=list)
    stall_findings: list[Finding] = field(default_factory=list)
    agent_reports: list[str] = field(default_factory=list)
    upstream_before: str = ""
    restarted: bool = False
    stalled_role: str = ""


@dataclass
class RunReport:
    achieved: bool
    attempts: int
    reason: str
    sha: str = ""
    push_detail: str = ""


def _locked_snapshot(cfg, journal: Chronicle) -> dict[str, str]:
    from hwloop.tools import ToolKit

    kit = ToolKit(cfg, journal, "harness", 0, [])
    return kit.snapshot_locked()


def _restore_locked(cfg, journal: Chronicle, snapshot: dict[str, str]) -> list[str]:
    """Put any locked file back exactly as the harness wrote it."""
    restored: list[str] = []
    for rel in snapshot:
        path = cfg.repo_dir / rel
        pristine = _pristine(cfg, rel)
        if pristine is None:
            continue
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != pristine:
            path.write_text(pristine, encoding="utf-8")
            restored.append(rel)
    if restored:
        journal.tamper(restored)
    return restored


def _pristine(cfg, rel: str) -> str | None:
    """Authoritative copy of a harness file, from the project's templates/goals."""
    templates = {
        "tb/tb_ddr4_ctrl.sv": cfg.project_root / "templates" / "tb" / "tb_ddr4_ctrl.sv",
        "GOAL.md": cfg.spec_md,
        "goals/goal.json": cfg.goal_json,
        "goals/ACCEPTANCE_PROTOCOL.md": cfg.goals_dir / "ACCEPTANCE_PROTOCOL.md",
    }
    src = templates.get(rel)
    return src.read_text(encoding="utf-8") if src and src.is_file() else None


def seed_target_repo(cfg, journal: Chronicle) -> list[str]:
    """Fill the repo with the harness files the agents must not edit."""
    files = {
        "rtl/ddr4_ctrl.sv": (cfg.project_root / "templates" / "rtl" / "ddr4_ctrl.sv").read_text(encoding="utf-8"),
        "tb/tb_ddr4_ctrl.sv": (cfg.project_root / "templates" / "tb" / "tb_ddr4_ctrl.sv").read_text(encoding="utf-8"),
        "GOAL.md": cfg.spec_md.read_text(encoding="utf-8"),
        "goals/goal.json": cfg.goal_json.read_text(encoding="utf-8"),
        "goals/ACCEPTANCE_PROTOCOL.md": (cfg.goals_dir / "ACCEPTANCE_PROTOCOL.md").read_text(encoding="utf-8"),
        ".gitignore": "obj_dir/\n__pycache__/\n*.pyc\n.scratch/\nnotes.md\nPLAN.md\nnotes/\n",
    }
    written = git_ops.seed_repo(cfg, files)
    journal.agent("harness", "seeded", ", ".join(written))
    return written


def _scope_findings(cfg, attempt: int, touched: list[str]) -> list[Finding]:
    out: list[Finding] = []
    for rel in touched:
        if (cfgmod.is_ignored(rel) or cfgmod.is_harness_written(cfg, rel)
                or cfgmod.is_shared_notes(cfg, rel) or cfgmod.is_shared_plan(cfg, rel)):
            continue
        if cfgmod.is_denied(rel):
            out.append(Finding(
                stage="SCOPE", attempt=attempt, file=rel,
                message=f"agent modified harness-locked path `{rel}`",
                fix_hint="work only in rtl/ or src/",
            ))
        elif not (rel.startswith("rtl/") or rel.startswith("src/")):
            out.append(Finding(
                stage="SCOPE", attempt=attempt, file=rel,
                message=f"agent changed `{rel}` which is outside rtl/ and src/",
                fix_hint="revert it; agents build the design under rtl/",
            ))
    return out


def _ensure_notes_ignored(cfg) -> None:
    """notes.md, PLAN.md and the notes/<commit>/ cache must never be committed."""
    path = cfg.repo_dir / ".gitignore"
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    for name in (cfg.shared_notes_name, cfg.shared_plan_name, cfg.notes_cache_name + "/"):
        if name not in text:
            text = text.rstrip() + f"\n{name}\n"
    path.write_text(text, encoding="utf-8")


def _reset_shared_notes(cfg, attempt: int) -> None:
    """Fresh notes.md every attempt: the previous attempt's notes died with the rollback.

    The harness seeds the header with the extracted contract and the testbench's own
    rules, so agents start from facts instead of re-reading the whole spec and tb.
    """
    _ensure_notes_ignored(cfg)
    from hwloop.contract import contract_section

    header = (
        f"# hw-loop attempt {attempt} - shared working notes\n\n"
        "Every agent appends its findings here with `update_notes` (file:line, cycle, "
        "decision). The next agent starts from this file and does NOT re-read what is "
        "already recorded. Scout opens it with the repo map, verifier closes it with "
        "the findings contract.\n\n"
        f"{contract_section(cfg)}\n"
    )
    cfg.shared_notes.write_text(header, encoding="utf-8")


# Marker that means "the architect has not written the plan yet this attempt".
_PLAN_EMPTY = "<!-- PLAN-EMPTY -->"


def _reset_shared_plan(cfg, attempt: int) -> None:
    """Wipe the plan at the start of every attempt: the implementer must never build
    from a stale architecture. The architect fills it with write_plan during the pass."""
    _ensure_notes_ignored(cfg)
    cfg.shared_plan.write_text(
        f"# hw-loop architecture - attempt {attempt}\n\n"
        f"The architect writes the complete plan here with write_plan. "
        f"The implementer implements exactly this, nothing else.\n{_PLAN_EMPTY}\n",
        encoding="utf-8",
    )


def _read_shared_plan(cfg) -> str:
    """The current attempt's plan, or '' when the architect has not written one yet."""
    if not cfg.shared_plan.is_file():
        return ""
    text = cfg.shared_plan.read_text(encoding="utf-8")
    return "" if _PLAN_EMPTY in text else text


def _cached_docs(cfg, kind: str = "") -> list[Path]:
    """Per-commit cache docs for the commit this attempt started from.

    kind filters by filename prefix (e.g. 'scout_' or 'plan_'); '' returns all.
    A commit that was already scouted produces files here, so the scout is skipped
    and its reports are injected instead of re-reading the codebase.
    """
    folder = cfg.notes_cache_for(cfg.current_upstream)
    if not folder.is_dir():
        return []
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix == ".md")
    if kind:
        files = [p for p in files if p.name.startswith(kind)]
    return files


def _read_cached_docs(cfg, kind: str = "") -> str:
    """Concatenate the per-commit cache docs into one text block."""
    docs = _cached_docs(cfg, kind)
    if not docs:
        return ""
    blocks = [f"# {p.name}\n\n{p.read_text(encoding='utf-8').strip()}" for p in docs]
    return "\n\n---\n\n".join(blocks)[-6000:]


def _read_shared_notes(cfg) -> str:
    if not cfg.shared_notes.is_file():
        return ""
    return cfg.shared_notes.read_text(encoding="utf-8")


def run_attempt(cfg, journal: Chronicle, attempt: int, task: str,
                prior_feedback: str, ui=None) -> AttemptReport:
    # 1. Always start from what GitHub has.
    upstream = git_ops.fetch_latest(cfg)
    cfg.current_upstream = upstream
    report = AttemptReport(attempt=attempt, perfect=False, upstream_before=upstream)
    journal.attempt_start(attempt, task, upstream)
    if ui is not None:
        ui.attempt(attempt, cfg.max_attempts, task, upstream)

    snapshot = _locked_snapshot(cfg, journal)

    # Fresh shared memory for this attempt, then pass it to every agent so each one
    # starts from the meticulous record instead of re-reading the codebase.
    _reset_shared_notes(cfg, attempt)
    _reset_shared_plan(cfg, attempt)

    def spawner(sub_role: str, sub_task: str, count: int):
        """Fan out sub-agents of a role; each writes its report into notes/<commit>/."""
        outcomes = []
        for i in range(1, count + 1):
            if ui is not None:
                ui.begin(f"{sub_role}#{i}")
            sub = run_agent(sub_role, cfg, journal, attempt,
                            f"{sub_task}\nSlice {i}/{count}: write your report to notes/<commit> "
                            f"with write_doc (name like {sub_role}_{i:02d}.md).",
                            context=feedback_text(report.gate_findings),
                            notes=_read_shared_notes(cfg),
                            plan=_read_shared_plan(cfg), ui=ui)
            journal.agent(f"{sub_role}#{i}", "sub-agent finished", sub.brief())
            if ui is not None and not sub.restarted:
                ui.finish(f"{sub_role}#{i}", sub.brief())
            outcomes.append(sub)
        return outcomes

    context = prior_feedback
    history: list[str] = []
    # A second detector watches the pipeline as a whole: if the agents start handing
    # each other the same notes, the whole cycle is repeating itself.
    pipeline_detector = RepetitionDetector(
        max_repeats=cfg.repeat_max_repeats,
        max_window=cfg.repeat_phrase_window,
    )
    for role in PIPELINE:
        if ui is not None:
            ui.begin(role)

        # Per-commit cache: a commit that was already scouted spends no tokens again.
        # The cached scout docs are injected into notes.md and the scout step is skipped.
        cached_scout = "" if role != "scout" else _read_cached_docs(cfg, "scout_")
        if role == "scout" and cached_scout:
            with open(cfg.shared_notes, "a", encoding="utf-8") as fh:
                fh.write(f"\n## SCOUT MAP (cached for commit {cfg.current_upstream})\n{cached_scout}\n")
            journal.agent("harness", "scout cached",
                          f"commit {cfg.current_upstream} already scouted; reusing notes/<sha>/ scout docs")
            if ui is not None:
                ui.note("scout", f"cached for commit {cfg.current_upstream}")
            continue

        # The architect writes the plan; everyone else builds from it. On a cache hit
        # the architect starts from its previous plan drafts for this commit (plus the
        # verifier's findings in context) and EDITS them, never re-planning from zero.
        if role == "architect":
            plan = _read_cached_docs(cfg, "plan_")
            scout_map = _read_cached_docs(cfg, "scout_")
        else:
            plan = _read_shared_plan(cfg) if role != "scout" else ""
            scout_map = ""
        outcome = run_agent(role, cfg, journal, attempt, task, context=context,
                            history=history, notes=_read_shared_notes(cfg),
                            plan=plan, scout_map=scout_map, spawner=spawner, ui=ui)
        if not outcome.restarted:
            journal.agent(role, "finished", outcome.brief())
        if ui is not None:
            if not outcome.restarted:
                ui.finish(role, outcome.brief())
        else:
            print(f"  [{attempt}] {role}: {outcome.brief()}")
        history.append(f"[{role}] {outcome.brief()}")
        report.agent_reports.append(f"[{role}] {outcome.report[:800]}")

        if outcome.restarted:
            report.restarted = True
            report.stalled_role = role
            tried = (f" after {outcome.compactions} context compaction(s)" if outcome.compactions
                     else " without a usable compaction")
            report.stall_findings.append(Finding(
                stage="LOOP", attempt=attempt, file="rtl/ddr4_ctrl.sv",
                message=(outcome.stall or f"agent `{role}` stalled in a repetition loop")
                        + f"{tried}",
                fix_hint=("restart the cycle with a different approach: pick one gate finding "
                          "by file:line and change that code instead of restating the plan"),
            ))
            journal.agent("harness", "cycle cut short",
                          f"{role} stalled; skipping the rest of the pipeline")
            break

        if not outcome.ok:
            journal.agent(role, "failed", outcome.report[:400])
            if ui is not None:
                ui.failed(role, outcome.report)
            else:
                print(f"  [{attempt}] {role} FAILED: {outcome.report[:300]}")
            break

        context = context + "\n\n[" + role + "]\n" + outcome.report[:1500]
        loop_signal = pipeline_detector.observe_text(outcome.report or "")
        if loop_signal is not None:
            report.restarted = True
            report.stalled_role = role
            report.stall_findings.append(Finding(
                stage="LOOP", attempt=attempt, file="rtl/ddr4_ctrl.sv",
                message=f"pipeline output is repeating itself — {loop_signal.render()}",
                fix_hint="restart the cycle from GitHub with a new plan item; do not restate prior notes",
            ))
            journal.agent("harness", "cycle cut short", loop_signal.render())
            break

    # 2-4. Audit, gate and repair in rounds. The pipeline result is gated; if it is not
    # PERFECT and editor_rounds > 0, a dedicated editor gets the exact findings and tries
    # one surgical fix per round before the whole attempt is rolled back. The locked-file
    # and scope audits re-run before every gate verdict, so a tampered file can never buy
    # a fake pass. When the cycle was cut short, gates are skipped entirely: the work is
    # thrown away anyway.
    if not report.restarted:
        report.tamper_findings = []
        report.scope_findings = []
        for _round in range(max(1, cfg.editor_rounds + 1)):
            tampered = _restore_locked(cfg, journal, snapshot)
            report.tamper_findings.extend(
                Finding(stage="TAMPER", attempt=attempt, file=rel,
                        message="harness-locked file was modified and has been restored",
                        fix_hint="never edit tb/, goals/, GOAL.md or the journal")
                for rel in tampered
            )
            restored = set(tampered)
            touched = [rel for rel in git_ops.status(cfg).dirty if rel not in restored]
            report.scope_findings.extend(_scope_findings(cfg, attempt, touched))

            results, _goal_report = run_all_gates(cfg, attempt)
            report.gate_findings = all_findings(results)
            for r in results:
                journal.gate(r.stage, r.passed, r.findings)

            perfect, reasons = perfection(results)
            perfect = perfect and not report.tamper_findings and not report.scope_findings
            report.perfect = perfect
            if ui is not None:
                ui.gates(results)
                ui.verdict(perfect, "; ".join(reasons))
            journal.agent("harness", "gate verdict", "PERFECT" if perfect else "; ".join(reasons))
            if perfect or _round >= cfg.editor_rounds:
                break

            # One surgical repair chance with the exact findings, before the rollback.
            repair = run_agent("editor", cfg, journal, attempt, task,
                               context=feedback_text(report.gate_findings),
                               notes=_read_shared_notes(cfg),
                               plan=_read_shared_plan(cfg), ui=ui)
            journal.agent("editor", f"repair round {_round + 1}", repair.brief())
            if repair.restarted:
                if ui is not None:
                    ui.stalled("editor", repair.stall)
                else:
                    print(f"  [{attempt}] editor round {_round + 1} STALLED: {repair.stall[:200]}")
                break
            if ui is not None:
                ui.finish("editor", repair.brief())
            else:
                print(f"  [{attempt}] editor round {_round + 1}: {repair.brief()}")
    else:
        tampered = _restore_locked(cfg, journal, snapshot)
        report.tamper_findings = [
            Finding(stage="TAMPER", attempt=attempt, file=rel,
                    message="harness-locked file was modified and has been restored",
                    fix_hint="never edit tb/, goals/, GOAL.md or the journal")
            for rel in tampered
        ]
        restored = set(tampered)
        touched = [rel for rel in git_ops.status(cfg).dirty if rel not in restored]
        report.scope_findings = _scope_findings(cfg, attempt, touched)
        journal.agent("harness", "gate verdict", "SKIPPED (cycle restarted)")

    # 5. Finale: the agent that says where the loop stands. It reads the verdict from
    #    the journal, makes the ending statement file (notes.md), and names the single
    #    next action when the ending point is not reached yet.
    if not report.restarted:
        finale = run_agent("finale", cfg, journal, attempt, task,
                           context=feedback_text(report.gate_findings),
                           notes=_read_shared_notes(cfg),
                           plan=_read_shared_plan(cfg), ui=ui)
        journal.agent("finale", "ending statement", finale.brief())
        if finale.restarted:
            if ui is not None:
                ui.stalled("finale", finale.stall)
            else:
                print(f"  [{attempt}] finale STALLED: {finale.stall[:200]}")
        elif ui is not None:
            ui.finish("finale", finale.brief())
        else:
            print(f"  [{attempt}] finale: {finale.brief()}")
    return report


def _preflight_llm(cfg, journal: Chronicle) -> str:
    """One tiny chat turn before spending an attempt on it.

    A dead endpoint used to look like 6 identical gate failures; this names the real
    cause (bad path, bad key, bad model id) immediately.
    """
    from llm_client import chat

    try:
        chat([{"role": "user", "content": "Reply with the single word OK."}],
             max_tokens=64, temperature=0.0, retries=1)
    except RuntimeError as exc:
        journal.halt(f"LLM endpoint unusable: {exc}")
        return str(exc)
    return ""


def run_loop(cfg, journal: Chronicle, task: str = DEFAULT_TASK, ui=None) -> RunReport:
    journal.run_start(cfg, check_goal(cfg, 0).name)
    prior_feedback = ""
    consecutive_restarts = 0

    problem = _preflight_llm(cfg, journal)
    if problem:
        if ui is not None:
            ui.halt(f"LLM endpoint unusable: {problem}")
        else:
            print(f"[LLM UNREACHABLE] {problem}")
        print("  fix LLM_API_URL / LLM_API_KEY / LLM_MODEL (the model id must be in the")
        print("  server's own list: `GET /v1/models`) and run again.")
        return RunReport(False, 0, f"HALT: LLM endpoint unusable: {problem}")

    attempt = 0
    while True:
        attempt += 1
        if attempt > cfg.max_attempts:
            if not cfg.loop_forever:
                break
            journal.agent("harness", "loop continues",
                          f"--loop: attempt {attempt} below PERFECT; picking up and adding more")
        started = time.time()
        report = run_attempt(cfg, journal, attempt, task, prior_feedback, ui=ui)

        if report.perfect:
            goal = check_goal(cfg, attempt)
            sha = git_ops.commit_local(cfg, f"hw-loop: perfect attempt {attempt}")
            journal.commit(sha, git_ops.status(cfg).dirty or ["(nothing new)"])
            journal.goal(goal.satisfied, goal.notes)
            push = push_after_perfect(cfg, journal)
            if ui is not None:
                ui.achieved(f"attempt {attempt} commit {push.sha or sha}")
            if push.pushed:
                return RunReport(True, attempt, "GOAL ACHIEVED", push.sha, push.detail)
            return RunReport(True, attempt, "perfect but not pushed", sha, push.detail)

        # Not perfect: throw the work away and reconnect to GitHub.
        findings = dedupe(report.stall_findings + report.tamper_findings +
                          report.scope_findings + report.gate_findings)
        reason = findings[0] if findings else None
        upstream, discarded = git_ops.rollback_to_latest_github(cfg, reason)

        if report.restarted:
            consecutive_restarts += 1
            journal.restart(attempt, report.stalled_role or "pipeline",
                            reason.message if reason else "agent repeated itself",
                            upstream, discarded, consecutive_restarts)
            if ui is not None:
                ui.restart(attempt, report.stalled_role or "pipeline",
                           reason.render() if reason else "agent repeated itself",
                           upstream, consecutive_restarts, cfg.max_cycle_restarts)
            else:
                print(f"[CYCLE RESTART] attempt {attempt} cut short ({time.time() - started:.0f}s): "
                      f"discarded {len(discarded)} file change(s), rolled back to the latest "
                      f"GitHub commit {upstream or 'HEAD'} and restarted the cycle "
                      f"({consecutive_restarts}/{cfg.max_cycle_restarts})")
                if reason:
                    print(f"    because {reason.render()}")
            prior_feedback = feedback_text(findings)
            if consecutive_restarts >= cfg.max_cycle_restarts:
                journal.halt(f"{consecutive_restarts} cycles in a row restarted because an agent "
                             f"repeated the same phrases ({report.stalled_role or 'pipeline'})")
                return RunReport(False, attempt,
                                 f"HALT: agents repeated themselves {consecutive_restarts} "
                                 f"cycles in a row")
            continue

        consecutive_restarts = 0
        journal.rollback(upstream, reason, discarded)
        if ui is not None:
            ui.rollback(upstream, reason, len(discarded))
            ui.findings(findings)
        else:
            print(f"[ROLLBACK TO GITHUB] attempt {attempt} discarded {len(discarded)} file change(s); "
                  f"restored {upstream or 'HEAD'}")
            if reason:
                print(f"    because {reason.render()}")
            print(f"[REJECTED] attempt {attempt} ({time.time() - started:.0f}s)\n"
                  f"{render_report(findings)[:2000]}")
        prior_feedback = feedback_text(findings)

        if ui is not None and ui.stop_requested:
            journal.halt("stopped by request")
            return RunReport(False, attempt, "STOPPED: you asked the loop to stop")

    journal.halt(f"{cfg.max_attempts} attempts without a perfect run")
    return RunReport(False, cfg.max_attempts, "HALT: never reached PERFECT")
