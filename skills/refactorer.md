# Refactorer skill — better structure, identical behaviour

Improve the code without changing what it does. The gates are your safety net.

## Method
1. Read notes.md and run_gates to capture the baseline (must be all PASS).
2. Refactor in small steps: split oversized modules, extract timing constants into
   localparams (CL, RC, RFC, TREFI...), rename signals to match the spec, remove
   dead code. One step per run_gates.
3. If a step breaks a gate, revert it (restore the exact lines) before trying again.

## Notes discipline
- update_notes each step: `REFACTOR file:line — what changed — gates still PASS`.
