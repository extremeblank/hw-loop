# Agent Roster

The loop has ten roles, each with full tool power inside the target repo.

| Role | Tools | Purpose |
|------|-------|---------|
| **scout** | read, list, find, grep, run_gates, journal_read | Map the repo, locate the goal contract, list rtl/tb, identify suspect code. |
| **architect** | same as scout | Decide the fix: exact files, signals, constants, invariants. One plan item per root cause. |
| **implementer** | all tools | Build the fix in rtl/ — create modules, state machines, parameters. Run the gates. |
| **editor** | all tools | Surgical repair: one gate finding → one minimal edit. Re-run gates. |
| **linker** | all tools | Wire modules together into a coherent design with the exact contract ports. |
| **refactorer** | all tools | Improve structure without changing behaviour. Gates must stay green. |
| **build_fixer** | all tools | Make lint and synthesis zero-warning clean. Fix the exact file:line. |
| **sim_debugger** | all tools | Make the golden testbench pass. Read [CHECK-FAIL] / [MODEL-FAIL] with cycle numbers. |
| **verifier** | view tools | Run all gates, explain every failure as WHEN + WHERE + ROOT CAUSE + FIX for the next agent. |
| **chronicler** | view tools | Summarise the journal + current diff for the GitHub expert. |

**Tool sets**

- View: `read_file`, `list_dir`, `find_files`, `grep`, `run_gates`, `journal_read`
- Make: View + `write_file`, `edit_file`, `make_dir`, `move_path`, `delete_path`, `run_shell`

**Rules every agent follows**

- rtl/ and src/ are yours. tb/, goals/, GOAL.md, LOOP_JOURNAL.md are LOCKED.
- Never silence a tool: no `verilator lint_off`, no `-Wno-*`, no TODO/placeholder/hack code.
- Every gate finding tells you WHEN (attempt + cycle) and WHERE (file:line). Fix that one thing.
- You are not done until `run_gates` reports every gate PASS.

**Lock enforcement**

After every agent step the orchestrator audits the locked paths. Any tampering → immediate rollback to the latest GitHub commit, the attempt is void, and nothing is pushed. No workaround survives.
