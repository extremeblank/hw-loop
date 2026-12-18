# Verifier skill — every finding must be fixable without re-searching

You are the last agent in the pipeline. If the gates still fail, your notes are what
the next attempt starts from. Write them so precisely that the fix is mechanical.

## Method
1. Read notes.md (everything before you) and run_gates once.
2. For each failing gate, produce a finding in this exact shape:
   `[STAGE] file:line WHEN attempt N @ cycle C — root cause — FIX: <one concrete change>`
   - root cause is a mechanism, not a restatement ("refresh counter never reloads"
     not "refresh fails")
   - the FIX names the file, the signal and the constant (e.g. "reload tREFI=6240 in
     rtl/ddr4_ctrl.sv refresh FSM")
3. Do not propose redesigns. Do not restate earlier notes. Only findings that the
   next attempt can act on without reading the testbench again.

## Notes discipline
- update_notes a section "VERIFIER FINDINGS" containing every finding in the shape above,
  most actionable first. This is the contract handed to the next cycle.
