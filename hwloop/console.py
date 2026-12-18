"""Live board for the hw-loop agent cycle.

One set of state, one navigation function, two renderers:

- curses TUI (real terminal): agent list on the left, the chosen agent's chat on
  the right, a header showing the attempt and which GitHub commit we rolled back
  to, and a status bar. In the list, Up/Down highlights an agent and Enter/1-9
  opens its chat. Inside a chat, j/k move the cursor over the agent's actions and
  Enter/Space opens one closed or closes one open: tool calls, thinking blocks and
  file edits are all collapsible. Edits render as a git-style diff table with
  red removed lines, green added lines and IDE-like syntax colours.
- plain colored lines (piped output, `--no-ui`, or curses unavailable): the same
  board, the same chat and the same diff tables, printed as lines. Keys still work
  through `KeyNav`; when there is no keyboard it reports itself inactive.

Every symbol in this module is defined exactly once.
"""

from __future__ import annotations

import json
import os
import queue
import re
import select
import sys
import textwrap
import threading
import time
import types
from dataclasses import dataclass, field
from typing import Any

try:
    import curses
except ImportError:  # pragma: no cover - curses ships with CPython on Linux/macOS
    curses = types.ModuleType("curses")  # type: ignore[assignment]
_HAS_CURSES = hasattr(curses, "wrapper")

try:
    import termios
    import tty
except ImportError:  # pragma: no cover - no termios on Windows
    termios = types.ModuleType("termios")  # type: ignore[assignment]
    tty = types.ModuleType("tty")  # type: ignore[assignment]
_HAS_TERMIOS = hasattr(termios, "tcgetattr")

from hwloop import display
from hwloop.display import COMMENT, KEYWORD, MACRO, NAME, NUMBER, PLAIN, STRING, TYPE

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"
GRAY = "\033[90m"

ROLE_COLORS = {
    "scout": CYAN,
    "architect": BLUE,
    "implementer": MAGENTA,
    "editor": MAGENTA,
    "linker": MAGENTA,
    "refactorer": MAGENTA,
    "build_fixer": YELLOW,
    "sim_debugger": YELLOW,
    "verifier": GREEN,
    "chronicler": CYAN,
    "github_expert": BLUE,
    "harness": GRAY,
}

STATE_LABEL = {
    "waiting": ("waiting", GRAY),
    "running": ("working…", YELLOW),
    "done": ("done", GREEN),
    "stalled": ("stalled", RED),
    "failed": ("failed", RED),
}

CHAT_PLAIN_LIMIT = 16
BOARD_DETAIL_LIMIT = 44
HARNESS_LOG_KEEP = 80
PLAIN_WIDTH = 96
DIFF_ROWS_LIMIT = 40

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Syntax colours, plain mode: an IDE palette built from basic ANSI so it works on
# any terminal, with 256-color backgrounds used when the terminal offers them.
TOKEN_ANSI = {
    KEYWORD: "\033[1;34m",
    TYPE: "\033[33m",
    STRING: "\033[32m",
    NUMBER: "\033[35m",
    COMMENT: "\033[2;90m",
    MACRO: "\033[35m",
    NAME: "",
    PLAIN: "",
}
# Syntax colours, curses mode: which entry of the curses palette a token uses.
TOKEN_COLOR = {
    KEYWORD: BLUE,
    TYPE: YELLOW,
    STRING: GREEN,
    NUMBER: MAGENTA,
    COMMENT: GRAY,
    MACRO: MAGENTA,
}

# Row styles of the chat pane.
ROW_ANSI = {
    "say": "",
    "think": DIM,
    "tool": GRAY,
    "detail": DIM,
    "sys": DIM,
    "gap": DIM,
    "warn": YELLOW,
    "bad": RED,
    "diff_ctx": "",
    "diff_gutter": DIM,
}
DIFF_BG_256 = {"diff_add": "\033[48;5;22m", "diff_del": "\033[48;5;52m"}
DIFF_BG_8 = {"diff_add": "\033[42m", "diff_del": "\033[41m"}

KEY_HELP_LIST = "↑/↓ agents · Enter or 1-9 open a chat · v expand all · d diffs · q stop"
KEY_HELP_CHAT = "j/k actions · Enter/Space open-close · PgUp/PgDn scroll · ←/→ agent · Esc list · q stop"

# curses keyname() output -> the same names `KeyNav` produces, so nav logic exists once.
_CURSES_KEY_NAMES = {
    "KEY_UP": "up",
    "KEY_DOWN": "down",
    "KEY_LEFT": "left",
    "KEY_RIGHT": "right",
    "KEY_HOME": "home",
    "KEY_END": "end",
    "KEY_PPAGE": "pgup",
    "KEY_NPAGE": "pgdn",
    "KEY_ENTER": "enter",
    "KEY_RESIZE": "resize",
    "ESC": "esc",
    "\n": "enter",
    "\r": "enter",
    " ": "space",
    "^J": "enter",
    "^M": "enter",
    "^L": "refresh",
    "^C": "q",
    "^D": "q",
}

# Escape-sequence tails, mapped by hand because terminfo disagrees between
# terminals (xterm uses ESC O B, Linux uses ESC [ B) and `script` pipes CSI forms.
_CSI_NAMES = {
    "A": "up",
    "B": "down",
    "C": "right",
    "D": "left",
    "H": "home",
    "F": "end",
    "1": "home",
    "2": "insert",
    "3": "delete",
    "4": "end",
    "5": "pgup",
    "6": "pgdn",
}


def _first_line(text: str, limit: int) -> str:
    line = " ".join(str(text or "").split())
    if limit <= 1 or len(line) <= limit:
        return line
    return line[:limit - 1] + "…"


def supports_color(stream) -> bool:
    if os.environ.get("NO_COLOR") or os.environ.get("HWLOOP_NO_COLOR"):
        return False
    return getattr(stream, "isatty", lambda: False)() and os.environ.get("TERM") != "dumb"


def supports_256() -> bool:
    if not supports_color(sys.stdout):
        return False
    return "256" in os.environ.get("TERM", "") or os.environ.get("COLORTERM") in ("truecolor", "24bit")


class Paint:
    """ANSI paint for plain mode; curses uses its own palette."""

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def c(self, code: str, text: str) -> str:
        return f"{code}{text}{RESET}" if self.enabled and code else text

    def role(self, role: str) -> str:
        return self.c(ROLE_COLORS.get(role, GRAY), role)

    def head(self, text: str) -> str:
        return self.c(BOLD, text)

    def dim(self, text: str) -> str:
        return self.c(DIM, text)

    def ok(self, text: str) -> str:
        return self.c("\033[32;1m", text)

    def bad(self, text: str) -> str:
        return self.c("\033[31;1m", text)

    def warn(self, text: str) -> str:
        return self.c("\033[33;1m", text)


@dataclass
class UIEvent:
    """What just happened. State is mutated by the emitting thread; the event is a
    redraw request for the curses thread."""

    kind: str
    role: str = ""


@dataclass
class ChatItem:
    """One thing an agent did or said. Collapsible, so the chat stays readable."""

    kind: str                       # say | think | tool | note | sys | stall | compact | fail
    text: str                       # headline, always one line
    style: str = "say"
    icon: str = ""
    detail: list[str] = field(default_factory=list)
    diff: display.Diff | None = None
    lang: str | None = None
    expanded: bool = False


class KeyNav:
    """Raw-mode keyboard reader for plain (non-curses) mode.

    Constructing it is harmless: `active` stays False unless a real keyboard can
    be put into raw mode. It never crashes when stdin is piped.
    """

    def __init__(self, on_key):
        self.on_key = on_key
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._old_settings = None
        self._last_error = ""

    @property
    def active(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive() and not self._stop.is_set())

    def start(self) -> bool:
        if self.active:
            return True
        if not _HAS_TERMIOS:
            return False
        try:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                return False
            fd = sys.stdin.fileno()
            self._old_settings = termios.tcgetattr(fd)
        except OSError:
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread:
            thread.join(timeout=1.0)
        self._thread = None

    def _read_loop(self) -> None:
        fd = sys.stdin.fileno()
        try:
            tty.setraw(fd)
        except OSError:
            return
        try:
            while not self._stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.1)
                if not ready:
                    continue
                try:
                    raw = os.read(fd, 1)
                except OSError:
                    return
                if not raw:
                    return
                name = self._name_for(raw, fd)
                if name:
                    try:
                        self.on_key(name)
                    except Exception as exc:  # a broken key handler must not kill the reader
                        self._last_error = str(exc)
        finally:
            if self._old_settings is not None:
                termios.tcsetattr(fd, termios.TCSADRAIN, self._old_settings)

    @staticmethod
    def _name_for(raw: bytes, fd: int) -> str | None:
        ch = raw[0]
        if ch == 3:  # Ctrl-C
            return "q"
        if ch in (10, 13):
            return "enter"
        if ch == 27:
            # Escape: either a lone Esc or the start of a CSI sequence.
            ready, _, _ = select.select([fd], [], [], 0.05)
            if not ready:
                return "esc"
            seq = os.read(fd, 2)
            if seq.startswith(b"["):
                return {b"A": "up", b"B": "down", b"C": "right", b"D": "left",
                        b"H": "home", b"F": "end"}.get(seq[1:2], "esc")
            if seq.startswith(b"[["):
                return {b"A": "pgup", b"B": "pgdn"}.get(seq[2:3], "esc")
            return "esc"
        if ch in (8, 127):
            return "esc"
        if ch == 32:
            return "space"
        if 48 <= ch <= 57 or 65 <= ch <= 90 or 97 <= ch <= 122:
            return chr(ch)
        return None


class Dashboard:
    """Agent board: curses TUI when a terminal is available, plain lines otherwise."""

    def __init__(self, roles, enabled: bool = True, chatter: bool = True,
                 color: bool | None = None):
        self.roles = list(roles)
        self.enabled = bool(enabled)
        self.chatter = bool(chatter)
        auto_color = supports_color(sys.stdout) if color is None else bool(color)
        self.color = self.enabled and auto_color
        self.paint = Paint(self.color)
        self.curses_mode = self.enabled and _HAS_CURSES and sys.stdout.isatty()

        self.status: dict[str, str] = {}
        self.detail: dict[str, str] = {}
        self.ctx_pct: dict[str, int] = {}
        self.transcripts: dict[str, list[ChatItem]] = {}
        self._reset_roles()

        self.focus_idx = 0
        self.chat_open = False
        self.chat_cursor = 0
        self.list_scroll = 0
        self.chat_scroll = 0
        self.verbose_tools = True      # plain mode: show a line for every tool call
        self.expand_all = False        # `v`: every action in the chat is opened
        self.show_diffs = True         # `d`
        self.stop_requested = False

        self.attempt_num = 0
        self.max_attempts = 0
        self.task = ""
        self.upstream = ""
        self.last_verdict = ""
        self.harness_log: list[str] = []

        self._lock = threading.RLock()
        self._queue: queue.Queue = queue.Queue(maxsize=4096)
        self._thread: threading.Thread | None = None
        self._nav: KeyNav | None = None
        self._curses_ok = False
        self._curses_failed = False
        self._last_error = ""
        self._draw_errors = 0
        self._attr: dict[str, int] = {}
        self._diff_attr: dict[str, int] = {}
        self._wins: dict = {}
        self._stdscr: Any = None

    # ------------------------------------------------------------ role state
    def _reset_roles(self, roles=None) -> None:
        if roles is not None:
            self.roles = list(roles)
        self.status = {r: "waiting" for r in self.roles}
        self.detail = {r: "" for r in self.roles}
        self.ctx_pct = {r: 0 for r in self.roles}
        self.transcripts = {r: [] for r in self.roles}

    # ------------------------------------------------------------ lifecycle
    def start(self) -> bool:
        """Bring up the curses board; fall back to plain lines plus raw keys."""
        if self.curses_mode:
            self._thread = threading.Thread(target=self._run_curses, daemon=True)
            self._thread.start()
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not (self._curses_ok or self._curses_failed):
                time.sleep(0.02)
            if self._curses_ok:
                return True
            self.curses_mode = False
            if self._last_error:
                print(f"board: curses failed ({self._last_error}); falling back to colored lines")
        self._nav = KeyNav(self.on_key)
        return self._nav.start()

    def stop(self) -> None:
        if self._nav is not None:
            self._nav.stop()
        if self._thread is not None:
            try:
                self._queue.put_nowait(UIEvent(kind="quit"))
            except queue.Full:
                pass
            self._thread.join(timeout=1.5)
            self._thread = None

    # ------------------------------------------------------------ output path
    def _emit(self, kind: str, lines: list[str], log: bool = True) -> None:
        """Record what the harness decided, then print it or ask curses to redraw."""
        if log and lines:
            with self._lock:
                self.harness_log.extend(_ANSI_RE.sub("", line) for line in lines)
                del self.harness_log[:-HARNESS_LOG_KEEP]
        if self.curses_mode and self._curses_ok:
            try:
                self._queue.put_nowait(UIEvent(kind=kind))
            except queue.Full:
                pass
            return
        for line in lines:
            print(line)

    def _append(self, role: str, item: ChatItem) -> None:
        """Add one action to an agent's chat, following the tail when it is open."""
        with self._lock:
            items = self.transcripts.setdefault(role, [])
            was_tail = not items or self.chat_cursor >= len(items) - 1
            items.append(item)
            if self.chat_open and role == self._focused_role():
                if was_tail:
                    self.chat_cursor = len(items) - 1
                self.chat_cursor = min(self.chat_cursor, len(items) - 1)

    # ------------------------------------------------------------ plain board/chat
    def _line_attempt(self) -> str:
        title = f"attempt {self.attempt_num}/{self.max_attempts}"
        upstream = f"rolled back to GitHub {self.upstream}" if self.upstream else ""
        return f"{self.paint.head(title)} {self.paint.dim(upstream)}".rstrip()

    def _board_rows(self) -> list[tuple[int, str, str, str]]:
        rows = []
        for i, role in enumerate(self.roles):
            detail = self.detail.get(role, "")
            if not detail:
                # While an agent is still running, use the slot for its context fill.
                pct = self.ctx_pct.get(role, 0)
                detail = f"ctx {pct}%" if pct and self.status.get(role) == "running" else ""
            rows.append((i, role, self.status.get(role, "waiting"), detail))
        return rows

    def _board_lines(self) -> list[str]:
        rows = []
        for i, role, state, detail in self._board_rows():
            marker = "▶" if i == self.focus_idx else " "
            label, color = STATE_LABEL.get(state, (state, GRAY))
            line = (f"{marker} {i + 1:>2} "
                    f"{self.paint.c(ROLE_COLORS.get(role, GRAY), role.ljust(13))} "
                    f"{self.paint.c(color, label.ljust(9))} "
                    f"{self.paint.dim(_first_line(detail, BOARD_DETAIL_LIMIT))}")
            rows.append(line)
        return [self.paint.head("agents")] + rows

    def _focused_role(self) -> str:
        if 0 <= self.focus_idx < len(self.roles):
            return self.roles[self.focus_idx]
        return ""

    def _chat_lines(self) -> list[str]:
        role = self._focused_role()
        if not role:
            return []
        rows = self._chat_rows(role, PLAIN_WIDTH)
        shown = rows[-CHAT_PLAIN_LIMIT:]
        head = f"── {role} ──"
        if len(rows) > len(shown):
            head += self.paint.dim(f"  ({len(rows) - len(shown)} earlier rows)")
        head += self.paint.dim("  j/k then Enter to open-close an action")
        lines = [self.paint.head(head)]
        for _idx, style, cells in shown:
            lines.append("  " + self._render_plain(style, cells, role))
        if not shown:
            lines.append(self.paint.dim("   (nothing done yet)"))
        return lines

    def _log_lines(self) -> list[str]:
        """Plain-mode rendering of what the harness itself decided."""
        return [self.paint.head("── harness log ──")] + [
            self.paint.dim("   " + line) for line in self.harness_log[-CHAT_PLAIN_LIMIT:]
        ]

    def _render_plain(self, style: str, cells: list[tuple[str, str]], role: str = "") -> str:
        bg = self._diff_bg(style)
        body = ""
        for text, token in cells:
            code = TOKEN_ANSI.get(token, "")
            if not code or not self.paint.enabled:
                body += text
                continue
            body += f"{code}{text}{RESET}" if not bg else f"{code}{text}{RESET}{bg}"
        if style == "say":
            return self.paint.c(ROLE_COLORS.get(role, GRAY), body)
        if bg:
            return self.paint.c(bg, body)
        return self.paint.c(ROW_ANSI.get(style, ""), body)

    def _diff_bg(self, style: str) -> str:
        if style not in ("diff_add", "diff_del"):
            return ""
        return (DIFF_BG_256 if supports_256() else DIFF_BG_8)[style]

    # ------------------------------------------------------------ chat rows
    def _expanded(self, item: ChatItem) -> bool:
        return item.expanded or self.expand_all

    def _chat_rows(self, role: str, width: int) -> list[tuple[int, str, list[tuple[str, str]]]]:
        """Every visible row of an agent's chat: headline, then the opened detail."""
        rows: list[tuple[int, str, list[tuple[str, str]]]] = []
        for idx, item in enumerate(self.transcripts.get(role, [])):
            head = f"{item.icon} {item.text}" if item.icon else item.text
            rows.append((idx, item.style, self._cells(head, None)))
            if not self._expanded(item):
                continue
            # Detail lines are tool messages (JSON args, status text), not source code,
            # so they stay un-tokenised; only diff rows get IDE-style colours.
            for line in item.detail:
                for wrapped in self._wrap(line, None, width):
                    rows.append((idx, "detail", wrapped))
            if item.diff is not None and self.show_diffs:
                rows.extend(self._diff_rows(idx, item.diff, item.lang, width))
        return rows

    def _cells(self, text: str, lang: str | None) -> list[tuple[str, str]]:
        if not lang:
            return [(text, PLAIN)]
        return display.tokenize(text, lang)

    def _wrap(self, text: str, lang: str | None, width: int) -> list[list[tuple[str, str]]]:
        """Wrap a long line so nothing important is cut off by the pane."""
        width = max(16, width - 3)
        text = " ".join(str(text or "").split())
        if len(text) <= width:
            return [self._cells(text, lang)]
        return [self._cells(part, lang) for part in textwrap.wrap(text, width)] or []

    def _diff_rows(self, idx: int, diff: display.Diff, lang: str | None,
                   width: int) -> list[tuple[int, str, list[tuple[str, str]]]]:
        rows: list[tuple[int, str, list[tuple[str, str]]]] = [
            (idx, "diff_ctx", [(f"--- {diff.path}  {diff.stat()}", PLAIN)]),
        ]
        for row in diff.limited(DIFF_ROWS_LIMIT):
            if row.kind == "gap":
                rows.append((idx, "gap", [(row.text, PLAIN)]))
                continue
            marker = {"add": " +", "del": " -", "ctx": "   "}[row.kind]
            style = {"add": "diff_add", "del": "diff_del", "ctx": "diff_ctx"}[row.kind]
            old = f"{row.old_no:>5}" if row.old_no else "      "
            new = f"{row.new_no:>5}" if row.new_no else "      "
            cells = [(f"{old} {new}{marker}│ ", "gutter")]
            limit = max(8, width - 14)
            code = " ".join(str(row.text).split()) if row.kind != "ctx" else str(row.text)
            cells.extend(self._cells(code[:limit], lang))
            if len(code) > limit:
                cells.append(("…", PLAIN))
            rows.append((idx, style, cells))
        return rows

    # ------------------------------------------------------------ public events
    def attempt(self, attempt: int, max_attempts: int, task: str, upstream: str) -> None:
        with self._lock:
            self.attempt_num, self.max_attempts = int(attempt), int(max_attempts)
            self.task, self.upstream = task, upstream
            self._reset_roles()
            self.focus_idx = 0
            self.chat_open = False
            self.chat_cursor = 0
            self.list_scroll = 0
            self.chat_scroll = 0
            lines = [self._line_attempt(), *self._board_lines()]
            self.harness_log.append(_first_line(_ANSI_RE.sub("", self._line_attempt()), 200))
            del self.harness_log[:-HARNESS_LOG_KEEP]
        self._emit("attempt", lines, log=False)

    def begin(self, role: str) -> None:
        with self._lock:
            self.status.setdefault(role, "waiting")
            self.status[role] = "running"
        self._append(role, ChatItem(kind="sys", text="started", style="sys"))
        self._emit("begin", [f"  {self.paint.role(role)} {self.paint.dim('working…')}"], log=False)

    def think(self, role: str, text: str) -> None:
        """The model's own reasoning, kept separate from what it tells the loop."""
        if not text:
            return
        item = ChatItem(kind="think", text=_first_line(text, 100), style="think", icon="◌")
        item.detail = [line.strip() for line in text.splitlines() if line.strip()][:40]
        self._append(role, item)
        self._emit("think", [f"  {self.paint.dim(f'◌ {item.text}')}"], log=False)

    def say(self, role: str, text: str) -> None:
        if not text:
            return
        item = ChatItem(kind="say", text=_first_line(text, 140), style="say", expanded=True)
        item.detail = [line.strip() for line in text.splitlines() if line.strip()][1:20]
        self._append(role, item)
        lines = []
        if self.chatter:
            lines = [f"  {self.paint.dim('│')} {self.paint.role(role)} {item.text}"]
        self._emit("say", lines, log=False)

    def tool(self, role: str, name: str, arguments: dict, result: str, ok: bool = True,
             path: str = "", diff=None) -> None:
        icon, verb = display.tool_icon(name)
        target = path or display.tool_target(arguments)
        args = json.dumps(arguments, sort_keys=True)[:120]
        headline = f"{verb:<7} {target}" if target else verb
        item = ChatItem(kind="tool", text=headline, style="tool", icon=icon,
                        expanded=bool(diff and self.show_diffs),
                        lang=display.language_of(target))
        item.detail = [f"args {args}", f"result {_first_line(result, 1600)}"]
        if diff is not None and not diff.empty():
            item.diff = diff
        self._append(role, item)

        lines = []
        if self.verbose_tools:
            marker = self.paint.c(GRAY, icon) if ok else self.paint.bad("✗")
            lines = [(f"    {marker} {self.paint.dim(_first_line(f'{verb} {target}', 80))} "
                      f"{self.paint.dim(_first_line(result, 70))}")]
        if item.diff is not None and self.show_diffs:
            lines.extend(self._render_plain_row_set(self._diff_rows(len(self.transcripts.get(role, [])) - 1,
                                                                    item.diff, item.lang, PLAIN_WIDTH), role))
        self._emit("tool", lines, log=False)

    def _render_plain_row_set(self, rows, role: str) -> list[str]:
        return ["      " + self._render_plain(style, cells, role) for _idx, style, cells in rows]

    def note(self, role: str, text: str) -> None:
        self._append(role, ChatItem(kind="note", text=text, style="warn", expanded=True))
        self._emit("note", [f"  {self.paint.warn(_first_line(text, 140))}"])

    def finish(self, role: str, brief: str) -> None:
        with self._lock:
            self.status.setdefault(role, "waiting")
            self.status[role] = "done"
            self.detail[role] = brief
        self._append(role, ChatItem(kind="sys", text=_first_line(brief, 140), style="sys"))
        self._emit("finish", [(f"  {self.paint.role(role)} {self.paint.ok('done')} "
                               f"{self.paint.dim(_first_line(brief, 120))}")])

    def stalled(self, role: str, why: str) -> None:
        with self._lock:
            self.status.setdefault(role, "waiting")
            self.status[role] = "stalled"
            self.detail[role] = "repeating itself"
        self._append(role, ChatItem(kind="stall", text=_first_line(why, 140), style="bad",
                                   icon="!", expanded=True))
        self._emit("stalled", [(f"  {self.paint.role(role)} {self.paint.bad('STALL')} "
                                f"{_first_line(why, 140)}")])

    def context(self, role: str, used: int, limit: int) -> None:
        """How full this agent's context is, as a percentage of the compaction threshold.

        Nothing is printed for it: it is a live gauge on the agent list, so you can see
        compaction coming instead of wondering why it fired.
        """
        pct = int(used * 100 / max(1, int(limit)))
        with self._lock:
            if self.ctx_pct.get(role) == pct:
                return
            self.ctx_pct[role] = pct
        self._emit("context", [], log=False)

    def compacted(self, role: str, brief: str) -> None:
        self._append(role, ChatItem(kind="compact", text=_first_line(brief, 140), style="warn",
                                   icon="≈", expanded=True))
        self._emit("compacted", [(f"  {self.paint.role(role)} {self.paint.warn('CONTEXT COMPACTED')} "
                                  f"{self.paint.dim(_first_line(brief, 140))}")])

    def failed(self, role: str, why: str) -> None:
        with self._lock:
            self.status.setdefault(role, "waiting")
            self.status[role] = "failed"
            self.detail[role] = "aborted"
        self._append(role, ChatItem(kind="fail", text=_first_line(why, 160), style="bad",
                                   icon="✗", expanded=True))
        self._emit("failed", [(f"  {self.paint.role(role)} {self.paint.bad('FAILED')} "
                               f"{_first_line(why, 160)}")])

    def gates(self, results) -> None:
        parts = []
        for r in results:
            if getattr(r, "passed", False):
                parts.append(self.paint.ok(f"{r.stage} PASS"))
            else:
                parts.append(self.paint.bad(f"{r.stage} FAIL({len(getattr(r, 'findings', []) or [])})"))
        self._emit("gates", ["  " + "  ".join(parts)] if parts else [])

    def verdict(self, perfect: bool, text: str) -> None:
        self.last_verdict = "PERFECT" if perfect else _first_line(text, 160)
        if perfect:
            self._emit("verdict", [f"GATE VERDICT: {self.paint.ok('PERFECT')}"])
        else:
            self._emit("verdict", [(f"GATE VERDICT: {self.paint.bad('REJECTED')} "
                                    f"{self.paint.dim(self.last_verdict)}")])

    def rollback(self, sha: str, reason, discarded: int) -> None:
        lines = [self.paint.bad(f"[ROLLBACK TO GITHUB] {discarded} local change(s) discarded; "
                               f"work restarts from {sha or 'HEAD'}")]
        if reason:
            text = reason.render() if hasattr(reason, "render") else str(reason)
            lines.append(self.paint.dim(f"    because {_first_line(text, 180)}"))
        self._emit("rollback", lines)

    def findings(self, findings, limit: int = 8) -> None:
        lines = []
        for f in list(findings)[:limit]:
            lines.append("    " + (f.render() if hasattr(f, "render") else str(f)))
        extra = len(findings) - limit
        if extra > 0:
            lines.append(self.paint.dim(f"    … {extra} more in the journal"))
        self._emit("findings", lines)

    def restart(self, attempt: int, role: str, why: str, sha: str, consecutive: int, limit: int) -> None:
        self._emit("restart", [self.paint.warn(f"[CYCLE RESTART] attempt {attempt} restarted at {role} "
                                               f"from GitHub {sha or 'HEAD'}: {_first_line(why, 140)} "
                                               f"({consecutive}/{limit})")])

    def achieved(self, text: str) -> None:
        self._emit("achieved", [self.paint.ok(f"GOAL ACHIEVED {text}")])

    def halt(self, text: str) -> None:
        self._emit("halt", [self.paint.bad(f"HALT {text}")])

    # ------------------------------------------------------------ navigation
    def on_key(self, name: str) -> None:
        """One navigation function for curses, raw keys and tests alike."""
        key = str(name or "").strip().lower()
        lines: list[str] = []
        with self._lock:
            if key in ("q", "quit"):
                self.stop_requested = True
            elif key in ("esc", "escape", "h", "0"):
                if self.chat_open:
                    self.chat_open = False
                    lines = self._board_lines()
            elif key == "left":
                if self.chat_open:
                    self._switch_agent(-1)
                    lines = self._chat_lines()
                else:
                    self.chat_open = False
                    lines = self._board_lines()
            elif key == "right":
                if self.chat_open:
                    self._switch_agent(1)
                    lines = self._chat_lines()
                else:
                    self._open_chat()
                    lines = self._chat_lines()
            elif key in ("enter", "return", "l", "space", " "):
                if self.chat_open:
                    self._toggle_cursor()
                    lines = self._chat_lines()
                else:
                    self._open_chat()
                    lines = self._chat_lines()
            elif key in ("up", "k"):
                if self.chat_open:
                    self._move_cursor(-1)
                    lines = self._chat_lines()
                else:
                    self.focus_idx = (self.focus_idx - 1) % max(1, len(self.roles))
                    lines = self._board_lines()
            elif key in ("down", "j"):
                if self.chat_open:
                    self._move_cursor(1)
                    lines = self._chat_lines()
                else:
                    self.focus_idx = (self.focus_idx + 1) % max(1, len(self.roles))
                    lines = self._board_lines()
            elif key in ("pgup", "pageup"):
                self.chat_scroll = max(0, self.chat_scroll - 8)
                lines = self._chat_lines() if self.chat_open else self._log_lines()
            elif key in ("pgdn", "pagedown"):
                self.chat_scroll += 8
                lines = self._chat_lines() if self.chat_open else self._log_lines()
            elif key == "v":
                self.expand_all = not self.expand_all
                lines = self._chat_lines() if self.chat_open else self._board_lines()
            elif key == "c":
                self.expand_all = False
                self._collapse_all()
                lines = self._chat_lines() if self.chat_open else self._board_lines()
            elif key == "d":
                self.show_diffs = not self.show_diffs
                lines = self._chat_lines() if self.chat_open else self._board_lines()
            elif key == "tab":
                self.focus_idx = (self.focus_idx + 1) % max(1, len(self.roles))
                lines = self._chat_lines() if self.chat_open else self._board_lines()
            elif key.isdigit() and 1 <= int(key) <= 9:
                idx = int(key) - 1
                if idx < len(self.roles):
                    self.focus_idx = idx
                    self._open_chat()
                    lines = self._chat_lines()
            if self.curses_mode and self._curses_ok:
                self._safe_draw()
                return
        self._emit("key", lines, log=False)

    def _open_chat(self) -> None:
        self.chat_open = True
        self.chat_cursor = max(0, len(self.transcripts.get(self._focused_role(), [])) - 1)
        self.chat_scroll = 0

    def _switch_agent(self, step: int) -> None:
        self.focus_idx = (self.focus_idx + step) % max(1, len(self.roles))
        self.chat_cursor = max(0, len(self.transcripts.get(self._focused_role(), [])) - 1)
        self.chat_scroll = 0

    def _move_cursor(self, step: int) -> None:
        items = self.transcripts.get(self._focused_role(), [])
        if not items:
            return
        self.chat_cursor = max(0, min(self.chat_cursor + step, len(items) - 1))

    def _toggle_cursor(self) -> None:
        items = self.transcripts.get(self._focused_role(), [])
        if not items:
            return
        self.chat_cursor = max(0, min(self.chat_cursor, len(items) - 1))
        items[self.chat_cursor].expanded = not items[self.chat_cursor].expanded

    def _collapse_all(self) -> None:
        for item in self.transcripts.get(self._focused_role(), []):
            item.expanded = False

    # ------------------------------------------------------------ curses renderer
    def _run_curses(self) -> None:
        if not _HAS_CURSES:
            self._curses_failed = True
            return
        try:
            curses.wrapper(self._main_loop)
        except Exception as exc:  # a terminal problem must degrade to plain lines, never crash the loop
            self._last_error = str(exc)
            self._curses_failed = True
        finally:
            self._curses_ok = False

    def _main_loop(self, stdscr) -> None:
        curses.curs_set(0)
        stdscr.nodelay(True)
        stdscr.keypad(True)
        self._init_palette()

        self._stdscr = stdscr
        self._build_windows()
        self._curses_ok = True
        if not self._safe_draw():
            return

        while True:
            if self._drain() and not self._safe_draw():
                return
            if self.stop_requested:
                return

            name = self._read_key(stdscr)
            if name is None:
                time.sleep(0.03)
                continue
            if name == "resize":
                self._build_windows()
                if not self._safe_draw():
                    return
                continue
            self.on_key(name)
            if self.stop_requested:
                return

    def _init_palette(self) -> None:
        if not curses.has_colors():
            self._attr = {token: 0 for token in ROLE_COLORS.values()}
            self._diff_attr = {}
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            curses.start_color()
            bg = curses.COLOR_BLACK
        palette = (
            (CYAN, curses.COLOR_CYAN),
            (BLUE, curses.COLOR_BLUE),
            (MAGENTA, curses.COLOR_MAGENTA),
            (YELLOW, curses.COLOR_YELLOW),
            (GREEN, curses.COLOR_GREEN),
            (RED, curses.COLOR_RED),
            (GRAY, curses.COLOR_WHITE),
        )
        for idx, (token, fg) in enumerate(palette, start=1):
            curses.init_pair(idx, fg, bg)
            self._attr[token] = curses.color_pair(idx)

        if curses.COLORS >= 256:
            # Dark red/green backgrounds, the way an editor marks removed and added lines.
            curses.init_pair(8, curses.COLOR_WHITE, 22)
            curses.init_pair(9, curses.COLOR_WHITE, 52)
            self._diff_attr = {"diff_add": curses.color_pair(8), "diff_del": curses.color_pair(9)}
        else:
            self._diff_attr = {"diff_add": curses.color_pair(2) | curses.A_BOLD,
                               "diff_del": curses.color_pair(1) | curses.A_BOLD}

    def _drain(self) -> bool:
        """Apply every queued event; returns True if anything arrived."""
        drained = False
        while True:
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break
            drained = True
            if event.kind == "quit":
                self.stop_requested = True
        return drained

    def _read_key(self, stdscr) -> str | None:
        """One key -> one name, composing escape sequences instead of trusting keypad()."""
        ch = stdscr.getch()
        if ch == -1:
            return None
        if ch != 27:
            name = curses.keyname(ch).decode("ascii", "ignore")
            return _CURSES_KEY_NAMES.get(name) or name.lower()

        nxt = stdscr.getch()
        if nxt not in (ord("["), ord("O")):
            return "esc"
        fin = stdscr.getch()
        if fin == -1:
            return "esc"
        key = chr(fin) if 32 <= fin < 127 else ""
        if not key:
            return "esc"
        if key.isdigit() and nxt == ord("["):
            tail = stdscr.getch()
            if tail == ord("~"):
                return _CSI_NAMES.get(key, "esc")
            if tail == ord(";"):
                return _CSI_NAMES.get(chr(stdscr.getch()), "esc")
            return _CSI_NAMES.get(chr(tail) if 32 <= tail < 127 else "", "esc")
        return _CSI_NAMES.get(key, "esc")

    def _build_windows(self) -> None:
        stdscr = self._stdscr
        if stdscr is None:
            return
        h, w = stdscr.getmaxyx()
        list_w = max(28, min(46, (w * 2) // 5))
        chat_w = max(20, w - list_w)
        body_h = max(3, h - 5)
        self._wins = {
            "header": curses.newwin(4, w, 0, 0),
            "list": curses.newwin(body_h, list_w, 4, 0),
            "chat": curses.newwin(body_h, chat_w, 4, list_w),
            "status": curses.newwin(1, w, h - 1, 0),
            "sizes": (h, w, list_w, chat_w, body_h),
        }
        for win in (self._wins["list"], self._wins["chat"]):
            win.keypad(True)
            win.scrollok(True)

    def _put(self, win, row: int, col: int, text: str, attr: int = 0) -> int:
        """Write text at (row, col); returns the column to continue at."""
        if not text:
            return col
        _, w = win.getmaxyx()
        room = max(0, w - col - 1)
        if room <= 0:
            return col
        clipped = text[:room]
        try:
            win.addstr(row, col, clipped, attr)
        except curses.error:
            pass
        return col + len(clipped)

    def _row_attr(self, style: str, role: str = "") -> int:
        if style in self._diff_attr:
            return self._diff_attr[style]
        if style == "say":
            return self._attr.get(ROLE_COLORS.get(role, GRAY), 0)
        if style in ("tool", "sys", "detail", "gap"):
            return self._attr.get(GRAY, 0) | curses.A_DIM
        if style == "think":
            return curses.A_DIM
        if style == "warn":
            return self._attr.get(YELLOW, 0)
        if style == "bad":
            return self._attr.get(RED, 0) | curses.A_BOLD
        return 0

    def _token_attr(self, token: str) -> int:
        color = TOKEN_COLOR.get(token)
        return self._attr.get(color, 0) if color else 0

    def _draw_cells(self, win, row: int, cells: list[tuple[str, str]], base_attr: int,
                    fill: bool = False) -> None:
        col = 0
        for text, token in cells:
            col = self._put(win, row, col, text, base_attr | self._token_attr(token))
        if fill:
            self._put(win, row, col, " " * 200, base_attr)

    def _safe_draw(self) -> bool:
        """A broken frame must not take the whole run down: degrade after a few."""
        try:
            self._draw_all()
            self._draw_errors = 0
            return True
        except Exception as exc:  # terminal/drawing problem: fall back to plain lines
            self._draw_errors += 1
            self._last_error = f"{type(exc).__name__}: {exc}"
            return self._draw_errors < 5

    def _draw_all(self) -> None:
        if not (self._curses_ok and self._wins):
            return
        self._draw_header()
        self._draw_list()
        self._draw_chat()
        self._draw_status()
        curses.doupdate()

    def _draw_header(self) -> None:
        win = self._wins["header"]
        with self._lock:
            win.erase()
            _h, w = win.getmaxyx()
            title = f" hw-loop · attempt {self.attempt_num}/{self.max_attempts} "
            upstream = f" rolled back to GitHub {self.upstream}" if self.upstream else ""
            self._put(win, 0, 0, title + upstream, curses.A_BOLD | self._attr.get(GRAY, 0))
            self._put(win, 1, 0, _first_line(self.task, w - 2), curses.A_DIM)
            self._put(win, 2, 0, "─" * (w - 1), self._attr.get(GRAY, 0))
            self._put(win, 3, 0, KEY_HELP_LIST if not self.chat_open else KEY_HELP_CHAT, curses.A_DIM)
            win.noutrefresh()

    def _draw_list(self) -> None:
        win = self._wins["list"]
        win.erase()
        h, w = win.getmaxyx()
        with self._lock:
            rows = self._board_rows()
            if self.focus_idx < self.list_scroll:
                self.list_scroll = self.focus_idx
            elif self.focus_idx >= self.list_scroll + h - 1:
                self.list_scroll = max(0, self.focus_idx - h + 2)
            for i, role, state, detail in rows:
                row = i - self.list_scroll + 1
                if row < 1 or row >= h:
                    continue
                marker = "▶" if i == self.focus_idx else " "
                label, color = STATE_LABEL.get(state, (state, GRAY))
                attr = curses.A_REVERSE if i == self.focus_idx else 0
                role_color = self._attr.get(ROLE_COLORS.get(role, GRAY), 0)
                state_color = self._attr.get(color, 0)
                name_col, state_col = 4, 18
                self._put(win, row, 0, f"{marker}{i + 1:>2} {role[:name_col + 9]}", attr | role_color)
                if w > state_col + len(label):
                    self._put(win, row, state_col, label[: max(0, w - state_col - 1)], attr | state_color)
                if detail and w >= state_col + 20:
                    room = w - (state_col + len(label)) - 2
                    if room > 6:
                        self._put(win, row, state_col + len(label) + 1,
                                  _first_line(detail, room), attr | curses.A_DIM)
            if self.list_scroll:
                self._put(win, 0, 0, f"↑ {self.list_scroll} more", curses.A_DIM)
            win.noutrefresh()

    def _draw_chat(self) -> None:
        win = self._wins["chat"]
        win.erase()
        h, w = win.getmaxyx()
        with self._lock:
            role = self._focused_role()
            if not self.chat_open or not role:
                self._draw_harness_log(win, h, w)
                return

            items = self.transcripts.get(role, [])
            rows = self._chat_rows(role, w)
            room = max(1, h - 1)

            cursor_row = None
            for position, (idx, _style, _cells) in enumerate(rows):
                if idx == self.chat_cursor:
                    cursor_row = position
                    break
            if cursor_row is not None:
                if cursor_row < self.chat_scroll:
                    self.chat_scroll = cursor_row
                elif cursor_row >= self.chat_scroll + room:
                    self.chat_scroll = cursor_row - room + 1
            top = max(0, min(self.chat_scroll, max(0, len(rows) - 1)))

            opened = sum(1 for item in items if self._expanded(item))
            title = f"── {role} ──"
            state = STATE_LABEL.get(self.status.get(role, "waiting"), ("", GRAY))
            self._put(win, 0, 0,
                      f"{title} {state[0]}  {len(items)} actions · {opened} open",
                      curses.A_BOLD | self._attr.get(ROLE_COLORS.get(role, GRAY), 0))
            for offset, (idx, style, cells) in enumerate(rows[top:top + room]):
                base = self._row_attr(style, role)
                if idx == self.chat_cursor:
                    base |= curses.A_REVERSE
                self._draw_cells(win, offset + 1, cells, base,
                                 fill=style in ("diff_add", "diff_del"))
            win.noutrefresh()

    def _draw_harness_log(self, win, h: int, w: int) -> None:
        self._put(win, 0, 0, "── harness log ──", curses.A_BOLD)
        room = max(1, h - 2)
        log = self._wrap_log(self.harness_log, w)
        top = max(0, min(self.chat_scroll, max(0, len(log) - room)))
        for offset, line in enumerate(log[top:top + room]):
            self._put(win, offset + 1, 0, line, self._log_attr(line))
        self._put(win, h - 1, 0, "↑/↓ pick an agent · Enter or 1-9 read its chat", curses.A_DIM)
        win.noutrefresh()

    def _wrap_log(self, log: list[str], width: int) -> list[str]:
        width = max(12, width - 1)
        out: list[str] = []
        for line in log:
            if len(line) <= width:
                out.append(line)
                continue
            out.extend(textwrap.wrap(line, width) or [line[:width]])
        return out

    def _log_attr(self, text: str) -> int:
        if text.startswith(("HALT", "GATE VERDICT: REJECTED", "[SIM]", "[LINT]", "[SYNTH]",
                            "[SCOPE]", "[GOAL]", "[LOOP]", "[ROLLBACK")):
            return self._attr.get(RED, 0)
        if text.startswith(("GOAL ACHIEVED", "GATE VERDICT: PERFECT")):
            return self._attr.get(GREEN, 0) | curses.A_BOLD
        if text.startswith(("[CYCLE RESTART]", "CONTEXT COMPACTED", "STALL", "FAILED")):
            return self._attr.get(YELLOW, 0)
        return self._attr.get(GRAY, 0)

    def _draw_status(self) -> None:
        win = self._wins["status"]
        win.erase()
        with self._lock:
            mode = "chat" if self.chat_open else "list"
            tools = "all open" if self.expand_all else "open on demand"
            diffs = "diffs on" if self.show_diffs else "diffs off"
            verdict = f" · {self.last_verdict}" if self.last_verdict else ""
            text = f" {mode} · {tools} · {diffs} · q stop{verdict}"
            self._put(win, 0, 0, text, curses.A_REVERSE)
        win.noutrefresh()


def make_dashboard(roles, enabled: bool = True, chatter: bool = True,
                   color: bool | None = None) -> Dashboard:
    """Factory kept for callers that do not want to pick a renderer themselves."""
    return Dashboard(roles, enabled=enabled, chatter=chatter, color=color)
