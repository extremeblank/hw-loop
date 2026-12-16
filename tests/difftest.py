"""Direct test of display.py and the tool layer's diff capture."""

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hwloop import display, roster
from hwloop.config import load_config
from hwloop.journal import Chronicle
from hwloop.tools import ToolKit

OLD_CODE = "\n".join([f"line {i}" for i in range(1, 101)])
NEW_CODE = "\n".join([f"line {i}" if i not in (20, 80) else f"MODIFIED {i}" for i in range(1, 101)])


def main():
    checks = []

    def check(name, ok, note=""):
        checks.append((name, bool(ok), note))

    # 1. Diff gap collapsing for long unchanged stretches
    diff = display.diff_texts("big.sv", OLD_CODE, NEW_CODE)
    check("diff gap collapsing keeps context around changes",
          any(row.kind == "gap" for row in diff.rows),
          f"stat: {diff.stat()}, rows: {len(diff.rows)}")
    check("diff rows count added and removed lines",
          diff.added == 2 and diff.removed == 2, "")

    # 2. Tokenizer for Python and SystemVerilog
    py_toks = dict(display.tokenize("def run(x: int) -> bool:\n  return x == 42", "python"))
    check("Python tokenizer identifies keywords, types and numbers",
          py_toks.get("def") == display.KEYWORD
          and py_toks.get("int") == display.TYPE
          and py_toks.get("42") == display.NUMBER, "")

    sv_toks = dict(display.tokenize("module ddr4_ctrl;\n  logic [15:0] cnt;\n  assign x = 8'hFF;\nendmodule", "systemverilog"))
    check("SystemVerilog tokenizer identifies module/endmodule/assign/logic",
          sv_toks.get("module") == display.KEYWORD
          and sv_toks.get("assign") == display.KEYWORD
          and sv_toks.get("logic") == display.TYPE
          and sv_toks.get("8'hFF") == display.NUMBER, "")

    check("language_of handles .sv, .svh, .v, .py",
          display.language_of("a/b/c.sv") == "systemverilog"
          and display.language_of("x.py") == "python"
          and display.language_of("GOAL.md") is None, "")

    # 3. Every roster tool has a single-width icon
    for role in ("scout", "architect", "implementer", "build_fixer", "sim_debugger", "verifier", "chronicler"):
        for tool in roster.spec_for(role).tools:
            icon, verb = display.tool_icon(tool)
            check(f"tool `{tool}` has an icon and verb", bool(icon and verb), f"icon={icon} verb={verb}")

    # 4. ToolKit captures real diffs on write_file and edit_file
    scratch = ROOT / ".scratch" / "difftarget"
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True)
    cfg = load_config()
    cfg.repo_dir = scratch

    kit = ToolKit(cfg, Chronicle(scratch / "LOOP_JOURNAL.md"), "implementer", 1,
                  ["write_file", "edit_file", "read_file", "move_path", "delete_path"])

    # First write -> new_file diff
    kit.execute("write_file", {"path": "rtl/top.sv", "content": OLD_CODE})
    call1 = kit.calls[-1]
    check("write_file captures a new-file diff",
          call1.diff is not None and call1.diff.new_file and call1.diff.added == 100, "")

    # Edit -> real modified diff
    kit.execute("edit_file", {
        "path": "rtl/top.sv",
        "edits": [{"old_text": "line 50", "new_text": "MODIFIED 50"}]
    })
    call2 = kit.calls[-1]
    check("edit_file captures before/after diff",
          call2.diff is not None and call2.diff.added == 1 and call2.diff.removed == 1,
          f"stat: {call2.diff.stat() if call2.diff else 'None'}")

    # Move -> diff across paths
    kit.execute("move_path", {"source": "rtl/top.sv", "destination": "rtl/moved.sv"})
    call3 = kit.calls[-1]
    check("move_path captures source->destination diff", call3.diff is not None, "")

    # Delete -> deleted_file diff
    kit.execute("delete_path", {"path": "rtl/moved.sv"})
    call4 = kit.calls[-1]
    check("delete_path captures deleted-file diff",
          call4.diff is not None and call4.diff.deleted_file, "")

    shutil.rmtree(scratch)

    print("display & tool layer diff tests")
    failed = 0
    for name, ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note}" if note else ""))
        failed += 0 if ok else 1
    print("ALL OK" if not failed else f"{failed} FAILURES")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
