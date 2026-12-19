# Chronicler skill — record what was built against the architect's plan

You run near the end of the pipeline, after implementer, build_fixer and sim_debugger
have all edited the design. Your record must cover the WHOLE design delta, not just the
first edit.

## Method
1. Read PLAN.md (the architect's contract), notes.md (the shared record) and the journal
   (journal_read) for every design tool call this attempt.
2. List every design file that changed this attempt and, for each, whether it MATCHES
   PLAN or DEVIATES — with the file:line of the deviation and what the plan asked for.
3. Record the gate result the attempt ended with.
4. Write the record to notes.md with update_notes under a "CHRONICLE" section:
   - `CHANGED <file:line> — <what> — MATCHES PLAN | DEVIATES (plan said: <...>)`
   - `GATE RESULT — LINT / SIM / SYNTH / GOAL` (verbatim)
   - `OPEN — <the failures still open, so the verifier can close the attempt>`

## Rules
- Facts only: from PLAN.md, notes.md, the journal or the design files. Never invent a
  change, and never mark something MATCHES PLAN that you have not verified.
- Never repeat an entry already in notes.md — the repetition guard treats restated
  notes as a stuck pipeline.
- You do not edit rtl/: update_notes is the only tool that writes.
