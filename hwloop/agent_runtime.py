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

from hwloop import roster
from hwloop.context_compactor import compact, needs_compaction
from hwloop.findings import Finding, dedupe
from hwloop.repetition import RepetitionDetector
from hwloop.tools import ToolCall, ToolKit, ToolError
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
              context: str = "", history: list[str] | None = None, ui=None) -> AgentOutcome:
    spec = roster.spec_for(role)
    kit = ToolKit(cfg, journal, role, attempt, spec.tools)
    system = roster.system_prompt(role, cfg)

    def build_messages(compacted_brief: str) -> list[dict]:
        user = f"TASK: {task}\n"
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
            nonlocal report
            steps = 0
            for steps in range(1, steps_budget + 1):
                # A context that is simply too full makes models thrash and repeat
                # themselves, so compact before it gets that bad.
                if needs_compaction(msgs, cfg):
                    comp = compact(cfg, journal, role, msgs, kit.calls, kit.writes,
                                   reason=f"context over the {cfg.context_tokens}-token budget")
                    det.reset()
                    msgs[:] = comp.messages
                    if ui is not None:
                        ui.compacted(role, comp.brief())

                try:
                    text, calls = chat(
                        msgs,
                        tools=kit.schemas(),
                        max_tokens=spec.max_tokens,
                        temperature=spec.temperature,
                    )
                except RuntimeError as exc:
                    return f"LLM unavailable: {exc}", steps, "llm-down"

                msgs.append({"role": "assistant", "content": text or ""})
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
                        break
                    continue

                mutated = False
                for call in calls:
                    if signal is None:
                        signal = det.observe_call(call["name"], call["arguments"])
                    if signal is not None:
                        break
                    accepted = True
                    try:
                        result = kit.execute(call["name"], call["arguments"])
                        if call["name"] in MUTATING_TOOLS:
                            mutated = True
                    except ToolError as exc:
                        accepted = False
                        result = f"TOOL REJECTED: {exc}"
                        kit.calls.append(ToolCall(name=call["name"], arguments=call["arguments"],
                                                  result=str(exc), ok=False))
                    if ui is not None:
                        ui.tool(role, call["name"], call["arguments"], result, accepted)
                    msgs.append({
                        "role": "user",
                        "content": f"[tool {call['name']} result]\n{result[:4000]}",
                    })

                if signal is not None:
                    return report, steps, signal

                # Anything that changed the repo makes re-reading or re-running legitimate.
                if mutated:
                    det.note_progress()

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

        if life < max(1, cfg.compact_lives):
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


def render_outcome(outcome: AgentOutcome) -> str:
    body = outcome.report if isinstance(outcome.report, str) else json.dumps(outcome.report)
    return f"{outcome.brief()}\n{body[:1500]}"


def agent_findings(outcomes: list[AgentOutcome]) -> list[Finding]:
    return dedupe([f for o in outcomes for f in o.findings])
