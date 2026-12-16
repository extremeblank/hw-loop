"""End-to-end test of the real curses board.

Must run under a pty, e.g.

    TERM=xterm-256color (sleep 1.2; printf '\\x1b[B\\n\\x1b'; sleep 1.5; printf '3'; \\
        sleep 0.5; printf 'k\\n'; sleep 0.8; printf '5'; sleep 0.8; printf 'q') \\
        | script -qec "python3 .scratch/cursestest.py" /tmp/tty.txt

That keystroke stream means: Down, Enter (open a chat), Esc (back to the list),
3 (jump to implementer, whose chat shows the edit diff), k (walk the chat cursor
up one action), Enter (open that action), 5 (jump to sim_debugger), q (stop).
Agent events come from a background thread, exactly like the real loop, and one of
them is a file edit with a real diff. Checks are printed after curses is torn down.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hwloop import orchestrator
from hwloop.console import Dashboard
from hwloop.display import diff_texts
from hwloop.findings import Finding

ROLES = orchestrator.PIPELINE

OLD_SV = "module ddr4_ctrl;\n  logic [7:0] cnt;\nendmodule"
NEW_SV = "module ddr4_ctrl;\n  logic [21:0] wr_shift;\nendmodule"


def main() -> int:
    ui = Dashboard(ROLES, enabled=True, chatter=True)
    if not ui.curses_mode:
        print("SKIP: not a tty / no curses", file=sys.stderr)
        return 0

    seen: list[tuple[int, bool]] = []
    item_states: list[bool] = []

    def monitor() -> None:
        while time.monotonic() < deadline:
            seen.append((ui.focus_idx, ui.chat_open))
            role = ui.roles[ui.focus_idx] if ui.roles else ""
            items = ui.transcripts.get(role, [])
            if items and 0 <= ui.chat_cursor < len(items):
                item_states.append(ui._expanded(items[ui.chat_cursor]))
            time.sleep(0.1)

    def feed() -> None:
        time.sleep(0.3)
        ui.attempt(1, 6, "Make rtl/ddr4_ctrl.sv pass every gate", "c7d9807")
        for role in ROLES[:3]:
            time.sleep(0.2)
            ui.begin(role)
            ui.think(role, f"{role} reasoning: the write data is one cycle late.")
            ui.say(role, f"{role} is reading rtl/ddr4_ctrl.sv")
            ui.tool(role, "read_file", {"path": "rtl/ddr4_ctrl.sv"}, "module ddr4_ctrl", True,
                    path="rtl/ddr4_ctrl.sv")
            time.sleep(0.2)
            ui.finish(role, f"{role}: 4 steps, 1 file read")
        time.sleep(0.2)
        ui.begin("sim_debugger")
        ui.think("sim_debugger", "The sim fails at cycle 1080: tREFI is never reloaded, so the row decays.")
        ui.begin("implementer")
        ui.tool("implementer", "edit_file", {"path": "rtl/ddr4_ctrl.sv"}, "edited", True,
                path="rtl/ddr4_ctrl.sv",
                diff=diff_texts("rtl/ddr4_ctrl.sv", OLD_SV, NEW_SV))
        time.sleep(0.2)
        ui.gates([])
        ui.verdict(False, "SIM FAIL 413 findings")
        finding = Finding(stage="SIM", attempt=1, file="rtl/ddr4_ctrl.sv", line=88, cycle=1080,
                          message="tREFI never reloaded: refresh window expired",
                          fix_hint="reload tREFI every 3.9us at rtl/ddr4_ctrl.sv:88")
        ui.rollback("c7d9807", finding, 1)
        ui.findings([finding])
        ui.halt("test over")

    deadline = time.monotonic() + 6.0
    started = ui.start()
    threading.Thread(target=monitor, daemon=True).start()
    threading.Thread(target=feed, daemon=True).start()

    while time.monotonic() < deadline and not ui.stop_requested:
        time.sleep(0.1)
    ui.stop()

    focus_moves = len({idx for idx, _ in seen}) > 1
    chat_opened = any(open_ for _, open_ in seen)
    chat_closed = any((not open_) for _, open_ in seen[1:]) if chat_opened else False
    jumped = any(idx >= 4 for idx, _ in seen)

    checks = [
        ("curses board started", started is True and ui._curses_failed is False),
        ("keyboard stopped the loop", ui.stop_requested is True),
        ("Up/Down moved the highlight", focus_moves),
        ("Enter opened a chat pane", chat_opened),
        ("Esc went back to the list", chat_closed),
        ("curses thread exited cleanly", ui._thread is None),
        ("verdict/rollback/findings reached the curses harness log",
         any("GATE VERDICT" in line for line in ui.harness_log)
         and any("ROLLBACK TO GITHUB" in line for line in ui.harness_log)
         and any("WHEN attempt 1 @ cycle 1080" in line for line in ui.harness_log)),
        ("curses harness log has no ANSI codes",
         not any("\033[" in line for line in ui.harness_log)),
        ("1-9 jumped straight to an agent",
         jumped, "send the `5` key to see this pass"),
        ("an action was closed, then opened by the cursor",
         False in item_states and True in item_states,
         f"cursor states seen: {item_states}"),
    ]

    print("curses board tests", file=sys.stderr)
    failures = 0
    for name, ok, *note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {note[0]}" if note and not ok else ""), file=sys.stderr)
        failures += 0 if ok else 1
    print(f"focus/chat samples: {seen[:12]}", file=sys.stderr)
    if ui._last_error:
        print(f"curses error: {ui._last_error}", file=sys.stderr)
    print("ALL OK" if not failures else f"{failures} FAILURES", file=sys.stderr)
    return 1 if failures else 0


sys.exit(main())
