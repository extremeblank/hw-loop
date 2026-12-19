"""The agent runtime: a real tool-calling loop, not a prompt that returns a string.

Two guards work together here:
  - the repetition detector catches an agent that starts saying the same one or two
    phrases (or re-issuing the identical tool call) over and over
  - the context compactor then empties that agent's context and replaces it with a
    compacted brief, the way the editor's /compact command does, and the agent gets a
    second, shorter life from that clean context

Only if the compacted life also stalls does the cycle itself get cut short and rolled
back to GitHub.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from hwloop import config as cfgmod
from hwloop import roster
from hwloop.context_compactor import (
    compact,
    context_usage,
    looks_overfull,
    needs_compaction,
)
from hwloop.findings import Finding, dedupe
from hwloop.repetition import RepetitionDetector
from hwloop.tools import ToolCall, ToolError, ToolKit
from llm_client import chat

# Tools that change the repo. Any one of them is real progress, so repeating another
# call afterwards is legitimate - even when the same file is edited again and again.
MUTATING_TOOLS = frozenset({"write_file", "edit_file", "make_dir", "move_path",
                            "delete_path", "run_shell"})


@dataclass
class AgentOutcome:
    role: str
    report: str
    steps: int
    calls: list = field(default_factory=list)
    writes: set = field(default_factory=set)
    findings: list[Finding] = field(default_factory=list)
    ok: bool = True
    restarted: bool = False
    stall: str = ""
    compactions: int = 0

    def brief(self) -> str:
        extra = f", {self.compactions} context compaction(s)" if self.compactions else ""
        return (f"{self.role}: {self.steps} steps, {len(self.calls)} tool calls, "
                f"{len(self.writes)} file change(s){extra}")


def brief_path(cfg, role: str):
    """Where a role's compacted brief is kept between cycles (outside the repo)."""
    return cfg.scratch_dir / "context" / f"{role}.md"


def _load_prior_brief(cfg, role: str) -> str:
    path = brief_path(cfg, role)
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")[:2500]


def _save_brief(cfg, role: str, summary: str) -> None:
    path = brief_path(cfg, role)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(summary, encoding="utf-8")


def run_agent(role: str, cfg, journal, attempt: int, task: str,
              context: str = "", history: list[str] | None = None, notes: str = "",
              plan: str = "", scout_map: str = "", spawner=None, ui=None) -> AgentOutcome:
    spec = roster.spec_for(role)
    kit = ToolKit(cfg, journal, role, attempt, spec.tools, spawner=spawner)
    system = roster.system_prompt(role, cfg)
    can_write = any(tool in MUTATING_TOOLS for tool in spec.tools)

    def build_messages(compacted_brief: str) -> list[dict]:
        user = f"TASK: {task}\n"
        if scout_map:
            user += ("\nSCOUT MAP (the scout already mapped this commit - start from this, "
                     "do NOT re-read the whole codebase):\n" + scout_map[-5000:] + "\n")
        if plan:
            user += ("\nARCHITECT PLAN (the contract for this attempt - implement exactly "
                     "this, nothing else; the architect rewrote it this attempt):\n"
                     + plan[-6000:] + "\n")
        if notes:
            user += ("\nSHARED NOTES (the meticulous record from the agents before you. It is "
                     "the contract: use it, extend it with update_notes, and do NOT re-read what "
                     "it already records):\n" + notes[-6000:] + "\n")
        if context:
            user += f"\nCONTEXT (prior gate findings and prior agent notes):\n{context[-6000:]}\n"
        if history:
            user += "\nWHAT ALREADY HAPPENED THIS ATTEMPT:\n" + "\n".join(history)[-3000:] + "\n"
        if compacted_brief:
            user += ("\nCOMPACTED NOTES FROM EARLIER CYCLES (history, not a script):\n"
                     + compacted_brief + "\n")
        user += (
            "\nAct now with tools. Finish only when run_gates reports every gate PASS, "
            "then reply with a short summary of what you changed."
        )
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    report = ""
    total_steps = 0
    compactions = 0
    stall = None

    for life in range(1, max(1, cfg.compact_lives) + 1):
        compacted_brief = "" if life == 1 else _load_prior_brief(cfg, role)
        messages = build_messages(compacted_brief)
        budget = min(spec.max_steps, cfg.max_agent_steps) if life == 1 else cfg.compacted_steps
        detector = RepetitionDetector(
            max_repeats=cfg.repeat_max_repeats,
            max_window=cfg.repeat_phrase_window,
            max_call_repeats=cfg.repeat_tool_repeats,
        )

        def drive(msgs: list[dict], steps_budget: int, det: RepetitionDetector):
            """Run one life of the agent. Returns (report, steps, stall | None | 'llm-down')."""
            nonlocal report, compactions
            nudges = 0

            def empty_context(reason: str) -> bool:
                """Empty this context into a brief. False when it has none left."""
                nonlocal compactions
                if compactions >= cfg.max_compactions:
                    return False
                comp = compact(cfg, journal, role, msgs, kit.calls, kit.writes, reason=reason)
                compactions += 1
                det.reset()
                msgs[:] = comp.messages
                if ui is not None:
                    ui.compacted(role, comp.brief())
                return True

            def nudge_to_write() -> bool:
                """A write-capable agent that changed 0 design files is not done: push it."""
                nonlocal nudges, steps_budget
                if not (can_write and not kit.writes and nudges < 2):
                    return False
                nudges += 1
                steps_budget += 3
                msgs.append({
                    "role": "user",
                    "content": (f"You are the {role} and you made 0 file changes under rtl/. "
                                "The loop only advances when a design file actually changes. "
                                "Pick one gate finding, read the code it names, and use "
                                "write_file/edit_file on rtl/ right now."),
                })
                return True

            def nudge_plan() -> bool:
                """The architect's one deliverable is PLAN.md: if it finishes without
                writing it, push it. Reading alone is failure for the architect."""
                nonlocal nudges, steps_budget
                if role != "architect":
                    return False
                if cfgmod.plan_is_written(cfg) or nudges >= 2:
                    return False
                nudges += 1
                steps_budget += 3
                msgs.append({
                    "role": "user",
                    "content": ("You are the architect and you have NOT written the plan yet: "
                                "PLAN.md is still empty. Reading is failure. Call write_plan "
                                "right now with the COMPLETE architecture - exact module, ports, "
                                "signal names, widths, every constant, the FSMs, and the numbered "
                                "implementation order the implementer will follow literally."),
                })
                return True

            steps = 0
            while steps < steps_budget:
                steps += 1
                used, limit, _pct = context_usage(msgs, cfg)
                if ui is not None and hasattr(ui, "context"):
                    ui.context(role, used, limit)

                # Compaction is for a context that is FULL, nothing else: no timer and
                # no penalty for an agent that merely repeated itself.
                if needs_compaction(msgs, cfg) and not empty_context(
                        f"context full: ~{used}/{limit} estimated tokens"):
                    return (report, steps, Finding(
                        stage="LOOP", attempt=attempt,
                        message=(f"context is still over the {limit}-token budget after "
                                 f"{compactions} compaction(s)"),
                        fix_hint="raise MODEL_CONTEXT_TOKENS / COMPACT_TRIGGER_PCT, or lower "
                                 "the tool output the agent asks for",
                    ))

                try:
                    turn = chat(
                        msgs,
                        tools=kit.schemas(),
                        max_tokens=spec.max_tokens,
                        temperature=spec.temperature,
                    )
                except RuntimeError as exc:
                    # The server refusing the prompt for length is the clearest possible
                    # signal that the context is full, so compact and retry this step.
                    if looks_overfull(exc) and empty_context(
                            f"the API rejected the prompt as too long: {str(exc)[:200]}"):
                        continue
                    return f"LLM unavailable: {exc}", steps, "llm-down"

                # A stubbed or older client may return only (text, calls).
                text, calls = turn[0], turn[1]
                reasoning = turn[2] if len(turn) > 2 else ""

                msgs.append({"role": "assistant", "content": text or ""})
                if reasoning and ui is not None:
                    # Thinking is shown, but never fed back as part of the answer.
                    ui.think(role, reasoning)
                if text:
                    report = text
                    if ui is not None:
                        ui.say(role, text)

                # Same one or two phrases again means this agent has stopped thinking.
                signal = det.observe_text(text or "")

                if not calls:
                    if signal is not None:
                        return report, steps, signal
                    msgs.append({
                        "role": "user",
                        "content": ("You produced no tool call and no summary. "
                                    "Use a tool now or state the blocker."),
                    })
                    if steps >= steps_budget - 1:
                        if nudge_to_write() or nudge_plan():
                            continue
                        break
                    continue

                mutated = False
                for call in calls:
                    if signal is None:
                        signal = det.observe_call(call["name"], call["arguments"])
                    if signal is not None:
                        break
                    accepted = True
                    path, diff = "", None
                    try:
                        result = kit.execute(call["name"], call["arguments"])
                        if call["name"] in MUTATING_TOOLS:
                            mutated = True
                        recorded = kit.calls[-1] if kit.calls else None
                        if recorded is not None and recorded.name == call["name"]:
                            path, diff = recorded.path, recorded.diff
                    except ToolError as exc:
                        accepted = False
                        result = f"TOOL REJECTED: {exc}"
                        kit.calls.append(ToolCall(name=call["name"], arguments=call["arguments"],
                                                  result=str(exc), ok=False))
                    if ui is not None:
                        ui.tool(role, call["name"], call["arguments"], result, accepted,
                                path=path, diff=diff)
                    msgs.append({
                        "role": "user",
                        "content": f"[tool {call['name']} result]\n{result[:4000]}",
                    })

                if signal is not None:
                    return report, steps, signal

                # Anything that changed the repo makes re-reading or re-running legitimate.
                if mutated:
                    det.note_progress()

                # A role with write tools that finished without changing a design file has
                # not done its job: push it (bounded) instead of accepting the result.
                if nudge_to_write() or nudge_plan():
                    continue

            return report, steps, None

        report, steps, stall = drive(messages, budget, detector)
        total_steps += steps

        if stall is None:
            return AgentOutcome(role=role, report=report or "(no summary produced)",
                                steps=total_steps, calls=kit.calls, writes=kit.writes,
                                compactions=compactions)
        if stall == "llm-down":
            return AgentOutcome(role=role, report=report or "LLM unavailable",
                                steps=total_steps, calls=kit.calls, writes=kit.writes,
                                ok=False, compactions=compactions)

        journal.agent(role, "STUCK", stall.render())
        if ui is not None:
            ui.stalled(role, stall.render())

        # A repeating agent is a thinking failure, not a full context: by default the
        # cycle is cut short here and restarted from GitHub. COMPACT_ON_STALL=1 brings
        # back the older "empty the context and try the agent again" behaviour.
        if cfg.compact_on_stall and life < max(1, cfg.compact_lives):
            # Empty the context, hand back a compacted brief, try again in a clean window.
            comp = compact(cfg, journal, role, messages, kit.calls, kit.writes,
                           reason=stall.render())
            _save_brief(cfg, role, comp.summary)
            compactions += 1
            journal.agent(role, "RESTART FROM COMPACTED CONTEXT",
                          f"{comp.brief()}; {cfg.compacted_steps} steps left")
            if ui is not None:
                ui.compacted(role, f"{comp.brief()}; restarting with {cfg.compacted_steps} steps")
            continue

        return AgentOutcome(
            role=role,
            report=report or "(no summary produced)",
            steps=total_steps,
            calls=kit.calls,
            writes=kit.writes,
            ok=False,
            restarted=True,
            stall=stall.render() if stall not in (None, "llm-down") else str(stall),
            compactions=compactions,
        )

    # Unreachable in practice: every life either returns or continues with a fresh
    # context, and the last life cannot continue.
    return AgentOutcome(role=role, report=report or "(no summary produced)",
                        steps=total_steps, calls=kit.calls, writes=kit.writes,
                        ok=False, restarted=True, stall=str(stall), compactions=compactions)


def render_outcome(outcome: AgentOutcome) -> str:
    body = outcome.report if isinstance(outcome.report, str) else json.dumps(outcome.report)
    return f"{outcome.brief()}\n{body[:1500]}"


def agent_findings(outcomes: list[AgentOutcome]) -> list[Finding]:
    return dedupe([f for o in outcomes for f in o.findings])
