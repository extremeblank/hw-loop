"""Detects an agent that has started saying the same thing over and over.

An LLM agent that gets stuck does not usually fail loudly: it re-emits the same one
or two sentences (or re-issues the exact same tool call) until it burns its step
budget. That is wasted time and, worse, produces edits that are noise rather than
fixes.

This module watches the stream of phrases an agent emits, plus the tool calls it
issues, and raises a `RepetitionSignal` as soon as the same 1-2 phrase block has
appeared `max_repeats` times in a row. The orchestrator uses that signal to cut the
cycle short and restart it from the latest GitHub commit instead of letting the
agent keep talking.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

# Sentence-ish boundaries. Agents ramble in sentences, bullets and newlines.
_BOUNDARY = re.compile(r"[.!?\n;:]+")
_WS = re.compile(r"\s+")


def split_phrases(text: str, min_len: int = 8) -> list[str]:
    """Normalise agent prose into comparable phrases."""
    phrases: list[str] = []
    for chunk in _BOUNDARY.split(text or ""):
        phrase = _WS.sub(" ", chunk).strip().lower()
        if len(phrase) >= min_len:
            phrases.append(phrase)
    return phrases


@dataclass
class RepetitionSignal:
    kind: str          # "phrase" | "tool_call"
    phrase: str
    repeats: int
    window: int = 1

    def render(self) -> str:
        if self.kind == "tool_call":
            return (f"agent issued the identical tool call {self.repeats} times in a row "
                    f"with no file change in between: {self.phrase}")
        unit = "phrase" if self.window == 1 else f"{self.window}-phrase block"
        return (f"agent repeated the same {unit} {self.repeats} times in a row: "
                f"\"{self.phrase}\"")

    def finding_message(self, role: str) -> str:
        return f"agent `{role}` is stuck in a repetition loop — {self.render()}"

    def fix_hint(self) -> str:
        return ("the cycle was cut short and restarted from the latest GitHub commit; "
                "restate the plan as one concrete file:line change and use a different tool call")


class RepetitionDetector:
    """Flags an agent whose output collapses into a repeating 1 or 2 phrase loop."""

    def __init__(self, max_repeats: int = 3, max_window: int = 2,
                 max_call_repeats: int = 3, min_phrase_len: int = 8):
        self.max_repeats = max(2, max_repeats)
        self.max_window = max(1, min(max_window, 2))
        self.max_call_repeats = max(2, max_call_repeats)
        self.min_phrase_len = min_phrase_len
        self.phrases: list[str] = []
        self.call_counts: dict[str, int] = {}

    # ------------------------------------------------------------------ text
    def observe_text(self, text: str) -> RepetitionSignal | None:
        new = split_phrases(text, self.min_phrase_len)
        if not new:
            return None
        self.phrases.extend(new)
        # Keep the buffer bounded; only the tail can ever prove a loop.
        keep = (self.max_window * self.max_repeats) + 8
        if len(self.phrases) > keep:
            self.phrases = self.phrases[-keep:]
        return self._scan_phrases()

    def _scan_phrases(self) -> RepetitionSignal | None:
        for window in range(1, self.max_window + 1):
            need = window * self.max_repeats
            if len(self.phrases) < need:
                continue
            tail = self.phrases[-need:]
            chunk = tail[-window:]
            if all(tail[i:i + window] == chunk for i in range(0, need, window)):
                return RepetitionSignal(
                    kind="phrase",
                    phrase=" | ".join(chunk),
                    repeats=self.max_repeats,
                    window=window,
                )
        return None

    # ------------------------------------------------------------------ tools
    def observe_call(self, name: str, arguments: dict) -> RepetitionSignal | None:
        key = f"{name} {json.dumps(arguments, sort_keys=True)[:800]}"
        count = self.call_counts.get(key, 0) + 1
        self.call_counts[key] = count
        if count >= self.max_call_repeats:
            return RepetitionSignal(kind="tool_call", phrase=key, repeats=count)
        return None

    def note_progress(self) -> None:
        """A real edit happened, so repeating a call is no longer suspicious."""
        self.call_counts.clear()

    def reset(self) -> None:
        self.phrases.clear()
        self.call_counts.clear()
