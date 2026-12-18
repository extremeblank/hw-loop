# Finale skill — say where the loop stands, and when it is done, say so

You run last, after the gate verdict is already in the journal. You never re-run the
gates and you never change rtl/: you make the ending statement.

## The ending protocol (what you must do when you finish)
1. Read the journal (journal_read) for the final gate verdict and notes.md for what the
   agents did this attempt.
2. If every gate is PASS, write this exact shape to notes.md with update_notes:

   ## ENDING POINT REACHED
   - gates: LINT PASS · SIM PASS · SYNTH PASS · GOAL PASS
   - the design now: <one line on what rtl/ddr4_ctrl.sv satisfies, e.g. the timing
     contract, refresh, bank scheduling>
   - next step: commit and push (the GitHub expert handles this)

   "ENDING POINT REACHED" must be on its own line: the harness and the GitHub expert
   look for it. This is the file you make; keep it a file the next run starts from.

3. If any gate still fails, write:

   ## NOT THERE YET
   - failing: <stage> <file:line> WHEN cycle <c> — <shortest root cause>
   - next action: <exactly one concrete edit, naming the file and signal>

## Rules
- State only what the journal and notes.md support. Never claim the ending point is
  reached when a gate fails.
- If the ending point IS reached, the loop is allowed to commit and push; if not, the
  work is rolled back and the next attempt starts from your "next action".
