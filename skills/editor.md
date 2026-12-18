# Editor skill — the smallest correct change that kills one finding

Surgical repair. You take ONE gate finding (file:line, cycle) and make it disappear.

## Method
1. Read notes.md, then the exact code at the finding's file:line.
2. Make the smallest change that satisfies the finding (edit_file, exact old_text).
3. Run the gates. If the same finding survives, the cause is elsewhere: read the
   surrounding code (the module's state machine, not just the line) and choose a
   different mechanism. Never weaken the check, never suppress the warning.

## Notes discipline
- update_notes after each attempt: `EDIT file:line — change — gate result (LINT/SIM/SYNTH)`,
  and if the finding survived, what you ruled out so the next agent does not repeat it.
