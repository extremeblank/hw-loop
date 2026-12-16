"""Exercises the board, the collapsible chat, the diff table and key handling.

No keyboard, no repo, no LLM needed. Run:  python3 tests/uitest.py
"""
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hwloop import orchestrator
from hwloop.console import Dashboard, KeyNav, Paint, supports_color
from hwloop.display import diff_texts
from hwloop.findings import Finding

ROLES = orchestrator.PIPELINE

OLD_SV = (
    "module ddr4_ctrl;\n"
    "  logic [7:0] cnt;\n"
    "  always_ff @(posedge clk) begin\n"
    "    cnt <= cnt + 1;\n"
    "  end\n"
    "endmodule"
)
NEW_SV = (
    "module ddr4_ctrl;\n"
    "  logic [21:0] wr_shift;\n"
    "  always_ff @(posedge clk) begin\n"
    "    cnt <= cnt + 1;\n"
    "    wr_shift <= wr_shift << 1 | wr_req;\n"
    "  end\n"
    "endmodule"
)


class Gate:
    def __init__(self, stage, passed, findings):
        self.stage, self.passed, self.findings = stage, passed, findings


def main():
    checks = []
    buf = io.StringIO()

    ui = Dashboard(ROLES, enabled=True, chatter=True, color=True)
    with redirect_stdout(buf):
        ui.attempt(1, 6, "Make rtl/ddr4_ctrl.sv pass every gate", "c7d9807")
        ui.begin("scout")
        ui.think("scout", "The refresh counter never advances.\ntREFI is unused at line 88, so rows decay.")
        ui.say("scout", "The refresh counter never advances; tREFI is unused at line 88.")
        ui.tool("scout", "read_file", {"path": "rtl/ddr4_ctrl.sv"}, "module ddr4_ctrl (...)", True)
        ui.tool("scout", "write_file", {"path": "tb/x.sv"}, "TOOL REJECTED: locked", False)
        ui.finish("scout", "scout: 10 steps, 21 tool calls, 0 file change(s)")
        ui.begin("architect")
        ui.say("architect", "Plan: fix tREFI at rtl/ddr4_ctrl.sv:88, then precharge at :141.")
        ui.stalled("architect", "agent repeated the same phrase 3 times in a row: fix the refresh")
        ui.compacted("architect", "7 messages -> 3 (450 -> 424 est. tokens, llm)")
        ui.failed("implementer", "LLM unavailable: HTTP 404 model_not_found")
        ui.tool("implementer", "edit_file", {"path": "rtl/ddr4_ctrl.sv"},
                "edited rtl/ddr4_ctrl.sv: edit 0 applied", True,
                path="rtl/ddr4_ctrl.sv", diff=diff_texts("rtl/ddr4_ctrl.sv", OLD_SV, NEW_SV))
        ui.gates([Gate("LINT", True, []), Gate("SIM", False, [1] * 413),
                  Gate("SYNTH", True, []), Gate("GOAL", True, [])])
        ui.verdict(False, "SIM FAIL 413 findings")
        finding = Finding(stage="SIM", attempt=1, file="rtl/ddr4_ctrl.sv", line=88, cycle=1080,
                          message="tREFI never reloaded: refresh window expired",
                          fix_hint="reload tREFI every 3.9us at rtl/ddr4_ctrl.sv:88")
        ui.rollback("c7d9807", finding, 1)
        ui.findings([finding] * 12)
        ui.restart(2, "implementer", "stuck in a repetition loop", "c7d9807", 2, 3)
        ui.achieved("attempt 3 commit abc1234")
        ui.halt("never reached PERFECT")

        # keys: 1-9 open a chat directly, j/k move inside it, Enter/Space open and
        # close one action, Esc returns to the list, v expands all, q stops.
        ui.on_key("1")
        opened_scout = buf.getvalue()
        ui.on_key("k")              # walk up onto the rejected write_file action
        ui.on_key("enter")          # open that action
        opened_item = buf.getvalue()
        ui.on_key("enter")          # close it again
        closed_item = buf.getvalue()
        ui.on_key("v")
        ui.say("scout", "This line should appear because scout is the focused chat.")
        ui.on_key("esc")
        ui.on_key("q")

    out = buf.getvalue()

    def check(name, ok, note=""):
        checks.append((name, bool(ok), note))

    opened_delta = opened_item[len(opened_scout):]
    closed_delta = closed_item[len(opened_item):]

    check("board lists every agent with a number",
          all(str(i) in out and role in out for i, role in enumerate(ROLES, 1)),
          f"{len(ROLES)} roles found with numbers")
    check("colors are emitted", "\033[" in out, "ANSI codes present")
    check("agent statements are streamed", "tREFI is unused at line 88" in out, "")
    check("every tool call carries its icon",
          "▸" in out and "±" in out and "✗" in out, "read / edit / rejected markers")
    check("tool calls are not painted in role colors",
          "\033[36m▸" not in out and "\033[34m▸" not in out, "tool lines use one neutral marker")
    check("thinking is shown apart from what the agent says",
          "◌" in out and "rows decay" in opened_scout, "")
    check("an action opens with Enter and closes with Enter again",
          "args {" in opened_delta and "TOOL REJECTED" in opened_delta
          and "args {" not in closed_delta,
          "collapsed by default, opened by the cursor")
    check("an edit shows a git-style diff table",
          "--- rtl/ddr4_ctrl.sv  -1 +2" in out and "-│" in out and "+│" in out, "")
    check("the diff keeps both line numbers",
          "2        -│" in out and "2 +│" in out, "old line 2 removed, new line 2 added")
    check("removed lines get a red background",
          any(code in out for code in ("\033[48;5;52m", "\033[41m")), "")
    check("added lines get a green background",
          any(code in out for code in ("\033[48;5;22m", "\033[42m")), "")
    check("code is syntax coloured (keyword / type / number)",
          all(code in out for code in ("\033[1;34m", "\033[33m", "\033[35m")),
          "blue keywords, yellow types, magenta numbers")
    check("a chosen chat can be re-read",
          "── scout ──" in out and "The refresh counter never advances" in out, "")
    check("back to the agent list works",
          out.count("implementer") >= 4, "board re-rendered after Esc")
    check("stall / compaction / failure are labelled",
          "STALL" in out and "CONTEXT COMPACTED" in out and "FAILED" in out, "")
    check("gate verdicts are shown", "LINT PASS" in out and "SIM FAIL(413)" in out, "")
    check("findings show when and where", "WHEN attempt 1 @ cycle 1080" in out and "FIX" in out, "")
    check("rollback and restart are announced",
          "ROLLBACK TO GITHUB" in out and "CYCLE RESTART" in out, "")
    check("q asks the loop to stop", ui.stop_requested, "")
    check("KeyNav reports no keyboard instead of crashing",
          isinstance(KeyNav(lambda k: None), KeyNav) and not KeyNav(lambda k: None).active, "")
    check("navigation tracks the highlight and the open chat",
          ui.focus_idx == 0 and ui.chat_open is False and ui.expand_all is True,
          f"focus={ui.focus_idx} chat_open={ui.chat_open} expand_all={ui.expand_all}")
    check("no curses TUI is attempted when stdout is piped",
          ui.curses_mode is False and ui.start() is False, "")
    check("the harness log keeps verdict, rollback and findings",
          any("GATE VERDICT" in line for line in ui.harness_log)
          and any("ROLLBACK TO GITHUB" in line for line in ui.harness_log)
          and any("WHEN attempt 1 @ cycle 1080" in line for line in ui.harness_log), "")
    check("agent chatter and diffs are not mixed into the harness log",
          not any("tREFI is unused at line 88" in line for line in ui.harness_log)
          and not any("wr_shift" in line for line in ui.harness_log), "")
    check("the harness log has no escape codes (curses paints it itself)",
          not any("\033[" in line for line in ui.harness_log), "")

    plain = io.StringIO()
    with redirect_stdout(plain):
        quiet = Dashboard(ROLES, enabled=False, chatter=False)
        quiet.attempt(1, 6, "task", "sha")
        quiet.begin("scout")
        quiet.say("scout", "hidden chatter")
        quiet.tool("scout", "edit_file", {"path": "rtl/a.sv"}, "edited", True,
                   path="rtl/a.sv", diff=diff_texts("rtl/a.sv", "a", "b"))
        quiet.finish("scout", "scout: 3 steps")
    plain_out = plain.getvalue()
    check("no-color mode emits no escape codes", "\033[" not in plain_out, "")
    check("quiet mode hides agent chatter", "hidden chatter" not in plain_out, "")
    check("no-color mode still shows statuses", "done" in plain_out, "")
    check("no-color mode still shows the diff markers", "-│" in plain_out and "+│" in plain_out, "")
    check("supports_color is False when piped", not supports_color(io.StringIO()), "")

    print("ui board tests")
    failed = 0
    for name, ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note}" if note else ""))
        failed += 0 if ok else 1

    print("\n--- sample chat (what you would see) ---")
    print(out[:2600])
    print("ALL OK" if not failed else f"{failed} FAILURES")
    return 1 if failed else 0


sys.exit(main())
