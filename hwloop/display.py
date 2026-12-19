"""Editor-style rendering helpers: real diffs, tool icons and syntax colouring.

The board must show what an agent actually did to the code, not just that it did
something. So this module turns the before/after text of every write/edit into a
git-style diff, and splits code into tokens (keyword / type / string / number /
comment) so the board can colour them the way an IDE does.

Presentation stays in `console.py`: this module only says *what kind* a piece of
text is, and console decides which ANSI code or curses attribute that means.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

# ---------------------------------------------------------------- token kinds
KEYWORD = "keyword"
TYPE = "type"
STRING = "string"
NUMBER = "number"
COMMENT = "comment"
MACRO = "macro"
NAME = "name"
PLAIN = "plain"

MAX_DIFF_FILE_CHARS = 400_000

# ---------------------------------------------------------------- languages
PYTHON_KEYWORDS = frozenset("""
False None True and as assert async await break class continue def del elif else
except finally for from global if import in is lambda match case nonlocal not or
pass raise return try while yield
""".split())

PYTHON_TYPES = frozenset("""
bool bytes complex dict float frozenset int list memoryview object range set str
tuple bytearray Exception BaseException ValueError TypeError RuntimeError KeyError
IndexError AttributeError StopIteration NotImplementedError ArithmeticError OSError
print len range isinstance issubclass super property enumerate zip sorted reversed
map filter min max sum abs round repr format type getattr setattr hasattr iter next
self cls
""".split())

SV_KEYWORDS = frozenset("""
always always_comb always_ff always_latch assign begin break buf case casex casez default
do edge else end endcase endfunction endgenerate endinterface endmodule endpackage
endprimitive endtable endtask final for forever function generate if import initial
inout input interface join join_any join_none localparam module modport negedge
nested not or output package parameter posedge primitive program pure rand randc
repeat return rnand rnor rope rotate table task typedef union until var virtual void
while assert assume cover expect
and nand nornor xor xnor x nor
""".split())

SV_TYPES = frozenset("""
bit byte int integer longint real shortint signed unsigned supply0 supply1 time
timeprecision tri tri1 tri0 triand trior wand wreg uwire logic reg wire
""".split())

_LANG_BY_SUFFIX = {
    ".py": "python",
    ".sv": "systemverilog",
    ".svh": "systemverilog",
    ".v": "systemverilog",
    ".vh": "systemverilog",
}

_PY_TOKEN = re.compile(
    r"""
      (?P<comment>\#[^\n]*)
    | (?P<string>[rbfuBRFU]?(?:'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"))
    | (?P<number>\b(?:0[xXbBoO][0-9a-fA-F_]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)\b)
    | (?P<decorator>@[A-Za-z_][A-Za-z0-9_.]*)
    | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<other>[^\sA-Za-z0-9_]+)
    | (?P<space>\s+)
    """,
    re.VERBOSE,
)

_SV_TOKEN = re.compile(
    r"""
      (?P<comment>//[^\n]*|/\*[\s\S]*?\*/)
    | (?P<string>"(?:\\.|[^"\\\n])*")
    | (?P<number>\d*'[bBoOdDhH][0-9a-fA-F_xz?]+|\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?)
    | (?P<decorator>`[A-Za-z_][A-Za-z0-9_]*)
    | (?P<word>[A-Za-z_][A-Za-z0-9_$]*)
    | (?P<other>[^\sA-Za-z0-9_$]+)
    | (?P<space>\s+)
    """,
    re.VERBOSE,
)


def language_of(path: str) -> str | None:
    suffix = ("." + path.rsplit(".", 1)[-1]) if "." in path else ""
    return _LANG_BY_SUFFIX.get(suffix.lower())


def tokenize(text: str, lang: str | None) -> list[tuple[str, str]]:
    """Split code into (text, token_kind) segments. Unknown languages come back plain."""
    if not text or lang is None:
        return [(text, PLAIN)]
    pattern = {"python": _PY_TOKEN, "systemverilog": _SV_TOKEN}.get(lang)
    if pattern is None:
        return [(text, PLAIN)]

    keywords = PYTHON_KEYWORDS if lang == "python" else SV_KEYWORDS
    types = PYTHON_TYPES if lang == "python" else SV_TYPES

    out: list[tuple[str, str]] = []
    for match in pattern.finditer(text):
        kind = match.lastgroup
        value = match.group()
        if kind == "word":
            if value in keywords:
                out.append((value, KEYWORD))
            elif value in types:
                out.append((value, TYPE))
            elif value[:1].isupper() and lang == "systemverilog":
                out.append((value, TYPE))
            else:
                out.append((value, NAME))
        elif kind == "decorator":
            out.append((value, MACRO))
        elif kind in ("comment", "string", "number"):
            out.append((value, kind))
        else:
            out.append((value, PLAIN))
    return out


# ---------------------------------------------------------------- tool icons
# One icon per tool, so a wall of tool calls is readable at a glance. Plain
# single-width symbols: emoji break column alignment in a curses pane.
TOOL_ICONS = {
    "read_file": ("▸", "read"),
    "list_dir": ("▤", "list"),
    "find_files": ("◇", "find"),
    "grep": ("⌕", "search"),
    "write_file": ("✎", "write"),
    "edit_file": ("±", "edit"),
    "make_dir": ("⊕", "mkdir"),
    "move_path": ("→", "move"),
    "delete_path": ("×", "delete"),
    "run_shell": ("$", "shell"),
    "run_gates": ("⚙", "gates"),
    "journal_read": ("≡", "journal"),
    "update_notes": ("✍", "notes"),
    "write_plan": ("◈", "plan"),
    "write_doc": ("◇", "doc"),
    "spawn_agents": ("✧", "spawn"),
}
DEFAULT_ICON = ("·", "call")

# Tools whose result is code worth colouring and reading in full.
CODE_TOOLS = frozenset({"read_file", "grep", "journal_read"})
# Tools that change files, so they get a diff.
FILE_TOOLS = frozenset({"write_file", "edit_file", "delete_path", "move_path"})


def tool_icon(name: str) -> tuple[str, str]:
    return TOOL_ICONS.get(name, DEFAULT_ICON)


def tool_target(arguments: dict) -> str:
    """The path a tool call acts on, for the headline row."""
    for key in ("path", "source_path", "source", "destination_path", "destination"):
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


# ---------------------------------------------------------------- diffs
@dataclass
class DiffRow:
    kind: str  # "add" | "del" | "ctx" | "gap"
    text: str
    old_no: int | None = None
    new_no: int | None = None


@dataclass
class Diff:
    path: str
    rows: list[DiffRow] = field(default_factory=list)
    added: int = 0
    removed: int = 0
    new_file: bool = False
    deleted_file: bool = False

    def stat(self) -> str:
        if self.new_file:
            return f"new +{self.added}"
        if self.deleted_file:
            return f"deleted -{self.removed}"
        return f"-{self.removed} +{self.added}"

    def empty(self) -> bool:
        return self.added == 0 and self.removed == 0

    def limited(self, max_rows: int) -> list[DiffRow]:
        if len(self.rows) <= max_rows:
            return self.rows
        head = self.rows[:max_rows]
        return head + [DiffRow(kind="gap", text=f"… {len(self.rows) - max_rows} more changed line(s)")]


def _readable(text: str | None) -> str:
    if text is None:
        return ""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def diff_texts(path: str, before: str | None, after: str | None,
               context: int = 2, max_rows: int = 400) -> Diff:
    """A git-style diff with line numbers on both sides."""
    before, after = _readable(before), _readable(after)
    if len(before) > MAX_DIFF_FILE_CHARS or len(after) > MAX_DIFF_FILE_CHARS:
        return Diff(path=path, rows=[DiffRow(kind="gap", text="file too large to show")])

    old_lines = before.splitlines()
    new_lines = after.splitlines()
    diff = Diff(path=path, new_file=not old_lines and bool(new_lines),
                deleted_file=bool(old_lines) and not new_lines)

    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    emitted: list[DiffRow] = []
    old_no = 1
    new_no = 1

    def push_context(lo: int, hi: int) -> None:
        nonlocal old_no, new_no
        for index in range(lo, hi):
            emitted.append(DiffRow(kind="ctx", text=old_lines[index], old_no=old_no, new_no=new_no))
            old_no += 1
            new_no += 1

    groups = list(matcher.get_opcodes())
    for position, (tag, i1, i2, j1, j2) in enumerate(groups):
        if tag == "equal":
            length = i2 - i1
            next_tag = groups[position + 1][0] if position + 1 < len(groups) else None
            if position == 0 or next_tag is None or length <= 2 * context:
                push_context(i1, i2)
                continue
            # Collapse the middle of a long unchanged stretch, git-style.
            push_context(i1, i1 + context)
            emitted.append(DiffRow(kind="gap", text=f"… {length - 2 * context} unchanged line(s)"))
            old_no += length - 2 * context
            new_no += length - 2 * context
            push_context(i2 - context, i2)
            continue

        if i2 - i1 > context:
            push_context(i2 - context, i2)
        for index in range(i1, i2):
            emitted.append(DiffRow(kind="del", text=old_lines[index], old_no=old_no))
            diff.removed += 1
            old_no += 1
        for index in range(j1, j2):
            emitted.append(DiffRow(kind="add", text=new_lines[index], new_no=new_no))
            diff.added += 1
            new_no += 1
        if j2 - j1 > context:
            emitted.append(DiffRow(kind="gap", text=f"… {j2 - j1 - context} more added line(s)"))
            new_no += j2 - j1 - context

    diff.rows = emitted[:max_rows]
    if len(emitted) > max_rows:
        diff.rows.append(DiffRow(kind="gap", text=f"… {len(emitted) - max_rows} more line(s)"))
    return diff
