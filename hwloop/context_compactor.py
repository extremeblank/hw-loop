"""Context compaction for agents, the same job Zed's `/compact` slash command does.

Compaction fires ONLY when a context is genuinely full - either our estimate crosses
the configured threshold (MODEL_CONTEXT_TOKENS * COMPACT_TRIGGER_PCT, or an absolute
CONTEXT_TOKENS), or the endpoint itself refuses the prompt as too long. It never
fires because an agent repeated itself: that restarts the cycle from GitHub instead.

Throwing the *whole* context away is just as bad, because then the agent re-reads
every file from zero. So: empty the current context, replace it with a compacted
brief of what actually happened, and keep only the last few turns verbatim. The new
message list is what gets sent to the LLM endpoint from here on.

Two ways to build the brief:
  online  - `llm_client.compact_context()` asks the API to write it (optionally with a
            cheaper model via COMPACT_MODEL)
  offline - a deterministic digest built from the real tool calls, the real failures
            and the deduped assistant statements; needs no LLM at all
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from hwloop.findings import Finding
from llm_client import compact_context as _llm_compact

COMPACTION_PROMPT = """\
You compact the context of a stuck hardware-design agent, exactly like an editor's
/compact command. Output a dense brief that a fresh copy of the same agent will start
from. It must contain:
1. the task, in one line
2. every file the agent read or changed, by repo-relative path
3. every gate/tool failure it saw, keeping file:line and cycle numbers verbatim
4. the decisions it already made and what is still broken
5. the single next concrete action, naming the file and line
Never include greetings, restated opinions, repeated sentences or whole file bodies.
At most 40 lines. Write no preamble and no closing remark."""

_TOKEN_DIVISOR = 4

# When the endpoint itself refuses a prompt because it does not fit, that is the most
# reliable possible reading of "the context is full", so it triggers compaction too.
_OVERFULL_MARKERS = (
    "context length",
    "context window",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "reduce the length",
    "input is too long",
    "exceeds the model",
    "exceeds the maximum",
    "request too large",
)


def estimate_tokens(messages: list[dict]) -> int:
    """Rough token estimate; good enough to decide when a context is too full."""
    total = 0
    for msg in messages:
        content = msg.get("content")
        total += len(str(content or "")) // _TOKEN_DIVISOR + 8
        for call in msg.get("tool_calls") or []:
            total += len(json.dumps(call)) // _TOKEN_DIVISOR
    return total


def compact_threshold(cfg) -> int:
    """The configured token level at which a context counts as full."""
    return getattr(cfg, "compact_threshold", None) or cfg.context_tokens


def context_usage(messages: list[dict], cfg) -> tuple[int, int, int]:
    """(estimated tokens, threshold, percent of the threshold) for the board."""
    limit = compact_threshold(cfg)
    used = estimate_tokens(messages)
    return used, limit, min(999, int(used * 100 / max(1, limit)))


def needs_compaction(messages: list[dict], cfg) -> bool:
    """True only when the context is genuinely full: never because an agent repeated
    itself, never on a timer."""
    return estimate_tokens(messages) >= compact_threshold(cfg)


def looks_overfull(error: object) -> bool:
    """Did the API reject the turn because the prompt did not fit its window?"""
    text = str(error or "").lower()
    return any(marker in text for marker in _OVERFULL_MARKERS)


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit - 1] + "\u2026"


def _task_of(messages: list[dict]) -> str:
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = str(msg.get("content") or "")
        if content.startswith(("[tool ", "[COMPACTED")):
            continue
        return _clip(content, 900)
    return "(no task message found)"


def offline_brief(role: str, messages: list[dict], calls: list, writes: set[str],
                  max_chars: int) -> str:
    """Deterministic digest of what the agent really did. No LLM required."""
    lines: list[str] = [f"ROLE: {role}", f"TASK: {_task_of(messages)}"]

    if writes:
        lines.append("FILES CHANGED: " + ", ".join(sorted(writes)))
    else:
        lines.append("FILES CHANGED: none yet")

    if calls:
        lines.append(f"TOOL CALLS SO FAR ({len(calls)}):")
        for call in calls[-14:]:
            name = getattr(call, "name", "")
            args = json.dumps(getattr(call, "arguments", {}), sort_keys=True)[:120]
            status = "ok" if getattr(call, "ok", True) else "REJECTED"
            result = _clip(getattr(call, "result", ""), 180)
            lines.append(f"- {name} {args} [{status}] {result}")

    failures: list[str] = []
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = str(msg.get("content") or "")
        if "TOOL REJECTED" in content or "FAIL" in content or "%Error" in content:
            failures.append(_clip(content, 260))
    if failures:
        lines.append(f"FAILURES SEEN ({len(failures)}):")
        lines.extend(f"- {f}" for f in failures[-8:])

    notes: list[str] = []
    seen: set[str] = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        note = _clip(msg.get("content") or "", 200)
        key = note.lower()
        if note and key not in seen:
            seen.add(key)
            notes.append(note)
    if notes:
        lines.append("AGENT NOTES (deduped, oldest first):")
        lines.extend(f"- {n}" for n in notes[-6:])

    lines.append(
        "NEXT: pick ONE failure by file:line or cycle and change code with edit_file. "
        "Do not restate anything already listed above."
    )
    brief = "\n".join(lines)
    if len(brief) > max_chars:
        brief = brief[: max_chars - 1] + "\u2026"
    return brief


@dataclass
class CompactedContext:
    role: str
    reason: str
    messages: list[dict]
    summary: str
    via: str                      # "llm" | "offline"
    messages_before: int
    messages_after: int
    tokens_before: int
    tokens_after: int
    kept_turns: int = 0
    emptied_turns: int = 0
    findings: list[Finding] = field(default_factory=list)

    def brief(self) -> str:
        return (f"{self.messages_before} messages -> {self.messages_after} "
                f"({self.tokens_before} -> {self.tokens_after} est. tokens, {self.via}): "
                f"kept last {self.kept_turns}, emptied {self.emptied_turns}")


def _split(messages: list[dict], keep_turns: int) -> tuple[list[dict], list[dict], list[dict]]:
    """(system head, middle to summarize, tail to keep verbatim)."""
    head: list[dict] = []
    body = list(messages)
    if body and body[0].get("role") == "system":
        head = [body[0]]
        body = body[1:]

    keep = max(2, keep_turns)
    if len(body) <= keep:
        return head, [], body

    middle = body[:-keep]
    tail = body[-keep:]
    # Start the tail on an assistant turn so tool results keep their tool call.
    while tail and tail[0].get("role") != "assistant" and middle:
        middle.append(tail.pop(0))
    return head, middle, tail


def compact(cfg, journal, role: str, messages: list[dict], calls: list,
            writes: set[str], reason: str) -> CompactedContext:
    """Replace an agent's context with a compact brief plus its last few turns."""
    tokens_before = estimate_tokens(messages)
    head, middle, tail = _split(messages, cfg.compact_keep_turns)

    summary = ""
    via = "offline"
    if cfg.compact_with_llm and middle:
        try:
            summary = _llm_compact(
                head + middle,
                COMPACTION_PROMPT,
                max_tokens=cfg.compact_summary_tokens,
                model=cfg.compact_model or None,
            )
            if summary:
                via = "llm"
        except RuntimeError:
            summary = ""

    if not summary:
        summary = offline_brief(role, head + middle, calls, writes, cfg.compact_summary_chars)

    marker = (
        f"[COMPACTED CONTEXT - reason: {reason}. Earlier turns were emptied and replaced "
        f"by this brief. Treat it as history, not as a script: state something new and use "
        f"a tool.]"
    )
    kept = [{**msg, "content": _clip(str(msg.get("content") or ""), 1600)} for msg in tail]
    new_messages = head + [{"role": "user", "content": f"{marker}\n\n{summary}"}] + kept

    compacted = CompactedContext(
        role=role,
        reason=reason,
        messages=new_messages,
        summary=summary,
        via=via,
        messages_before=len(messages),
        messages_after=len(new_messages),
        tokens_before=tokens_before,
        tokens_after=estimate_tokens(new_messages),
        kept_turns=len(kept),
        emptied_turns=len(middle),
    )
    journal.compaction(role, compacted)
    return compacted
