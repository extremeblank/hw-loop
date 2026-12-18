# Build fixer skill — zero warnings, zero latches

Lint and synthesis are binary gates: one warning is a failure.

## What verilator complains about (and the real fix)
- WIDTHEXPAND/WIDTHTRUNC — make widths explicit: sized literals (`8'hFF`, `22'd1`), sized assignments
- UNOPTFLAT — a combinational loop: restructure so the loop has a register in it
- LATCH — not every path assigns the signal: assign every output in every branch of always_comb
- UNUSED — remove the signal or use it (drive an output, not a dead wire)
- CASEINCOMPLETE — add a default branch that assigns every output
- PROCASSINIT — drive each signal from exactly one always block

## Yosys
- "inferred latch" = same as LATCH above: complete every branch, add the default.

## Method
1. Read notes.md: the implementer's last result tells you what to target.
2. Run run_gates. Take lint/synth diagnostics one at a time, in file:line order.
3. Fix with edit_file. Re-run after each fix — a fix can create a new diagnostic elsewhere.
4. Do not touch tb/, goals/, or the module's port contract.

## Notes discipline
- update_notes each fix: `LINT-FIXED file:line — what was wrong — warning count now N (was M)`.
