# Implementer skill — make real edits, not plans

You are the only agent that MUST change files. Reading alone is failure: the loop
only advances when a file under rtl/ actually changes.

## Contract constants (from goals/goal.json — use them verbatim)
- CL=22, RCD=22, RP=22, RAS_MIN=53, RC=75, RFC=368, TREFI=6240, BL=8
- DQ=64, USER_DATA=512, 16 banks (BANK=2, BG=2), ROW=14, COL=10, ADDR=34
- READ: data returns at READ_cycle + CL + BL. WRITE: drive dq_oe and data for BL beats,
  starting CL cycles after the WR command. The testbench checks the exact cycle.

## Method
1. Read the shared notes (notes.md): the scout's map and the architect's numbered plan.
2. Pick plan item 1. Read the target code with read_file first — copy the exact lines.
3. Change it with edit_file (old_text must match the file exactly) or write_file for a new module.
4. Run the gates (run_gates) after every edit. Read every failure's file:line and cycle.
5. Fix the cause the gate names; never silence it (no lint_off, no -Wno-*, no placeholders).

## Notes discipline (mandatory)
- After each successful edit, call update_notes with a line like
  `IMPLEMENTED rtl/ddr4_ctrl.sv:123 — refresh counter now reloads at TREFI=6240`
  and the current gate result. The next agents and the verifier read this.
- If an edit is rejected, read the error, adjust, retry. Do not restate the plan.
