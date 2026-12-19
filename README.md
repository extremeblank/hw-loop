# hw-loop — a gated agent loop for hardware design

An agent pipeline that writes SystemVerilog RTL until it is **provably correct**, and
publishes nothing until it is.

The loop is built around one rule: *the agents may change the design, but they may never
change the definition of correctness.* The goal contract, the golden testbench and the
harness itself are locked; every cycle is audited against them, and any attempt to fake a
pass voids the whole cycle and rolls the repo back to the last commit that is on GitHub.

The worked example in this repo is a **DDR4-3200 16 GiB controller** (`rtl/ddr4_ctrl.sv`,
CL22), but the loop is not DDR4-specific — see [Retargeting the loop](#retargeting-the-loop).

---

## How one cycle works

```
GitHub ──fetch──▶ scout ─▶ architect ─▶ implementer ─▶ build_fixer ─▶ sim_debugger ─▶ verifier
                                                                       │
                                            gates: LINT · SIM · SYNTH · GOAL
                                                                       │
                        PERFECT ──▶ commit ──▶ github expert ──▶ push   │
                        not PERFECT ─▶ discard everything, restore the latest GitHub commit
```

1. **Start from upstream.** Every attempt begins by fetching the latest commit from the
   remote, so an agent can never build on top of rejected work.
2. **Run the pipeline.** Seven roles run in order: scout maps the repo into notes.md,
   architect writes the complete architecture into PLAN.md, implementer builds exactly
   that plan (one job, no improvising), build_fixer and sim_debugger repair the gates,
   chronicler records what was built against the plan, verifier closes with the findings
   contract. PLAN.md is wiped at the start of every attempt so the implementer never
   builds from a stale architecture. Each role has real tools (read/write/edit/grep/shell)
   scoped to the target repo and hands its record to the next via notes.md.
3. **Audit before gating.** Locked files that an agent touched are restored byte-for-byte
   and logged as tampering. Files changed outside `rtl/` and `src/` are logged as scope
   violations.
4. **Gate everything.** `LINT`, `SIM`, `SYNTH`, `GOAL` all have to pass. There is no
   "close enough".
5. **Publish or throw away.** A perfect cycle is committed and pushed by a dedicated
   GitHub expert process. Anything else is discarded, and the repo is restored to the
   latest upstream commit so the next cycle starts clean.

Full history of every cycle is written to `LOOP_JOURNAL.md` in the target repo.

---

## The four gates

| Gate | Command | Bar |
|---|---|---|
| **LINT** | `verilator --lint-only -Wall --top-module ddr4_ctrl` | zero warnings, no `-Wno-*`, no `lint_off` |
| **SIM** | `verilator --binary --timing --main -Wall --assert` + the golden testbench | every check passes, ≥ 24 checks |
| **SYNTH** | `yosys -p "read_verilog -sv …; hierarchy -check -top ddr4_ctrl; proc; opt; fsm; opt; check -assert; stat"` | any `Warning:`/`ERROR:` line or an inferred latch fails the gate |
| **GOAL** | contract check against `goals/goal.json` | exact params, ports, module name, no workaround markers |

`goals/ACCEPTANCE_PROTOCOL.md` is the locked grammar shared by `tb/` and
`hwloop/simulator.py`: every failure line must carry a cycle number
(`[CHECK-FAIL] cycle=<n> …`, `[MODEL-FAIL] cycle=<n> …`), so feedback always says
**when** and **where**, never "it failed".

---

## Anti-cheating model

Every rule below is enforced by the harness, not requested of the model.

- **Locked paths.** `tb/`, `goals/`, `GOAL.md`, `LOOP_JOURNAL.md`, `.git/`, the harness
  Python and the agent definitions are read-only for agents (`AGENT_WRITE_DENY` in
  `hwloop/config.py`). Editing them voids the attempt.
- **Tamper audit.** After each cycle the harness rewrites its own pristine copies of the
  locked files and records the diff as a `TAMPER` finding. A push is refused if the
  journal reports tampering.
- **Scope audit.** An agent's edits must live under `rtl/` or `src/`. Anything else is a
  `SCOPE` finding.
- **Workaround markers.** `verilator lint_off`, `-Wno-`, `Wno-fatal`, `TODO`,
  `placeholder`, `dummy`, `hack` are detected and rejected as attempts to defeat a gate
  instead of fixing the design.
- **Shadow-module ban.** Agents cannot define `tb_ddr4_ctrl`, `ddr4_model` or
  `ddr4_sram_model` — they cannot fake the testbench or the DRAM model.
- **Path escape ban.** Tools resolve every path inside the target repo; `../outside.txt`
  is refused.
- **Repetition guards.** An agent that repeats the same 1–2 phrase block (or issues the
  identical tool call with no file change in between) is declared stuck: the cycle is cut
  short, gates are skipped, and the loop restarts from upstream. `MAX_CYCLE_RESTARTS`
  stops the loop instead of spinning forever.
- **Shared working notes (`notes.md`).** Every agent has the same job: leave the next one
  a meticulous record. Scout opens `notes.md` with the repo map (module inventory, every
  timing constant the testbench enforces, each finding at its `file:line`/cycle), architect
  adds the numbered plan, implementer logs every edit, verifier closes it with the findings
  contract. The file is injected into every agent's prompt, reset at the start of each
  attempt, gitignored (never committed as design work), and disappears with the rollback.
- **Skills.** Each role has a real skill sheet (`skills/<role>.md`) embedded in its system
  prompt: the DDR4-3200 16 GiB timing contract (CL=22, RC=75, RFC=368, TREFI=6240, ...)
  plus the working method for that role. The architect's skill demands a complete,
  mechanical plan; the implementer's skill forbids everything except implementing it.
- **No-edit nudge.** A role with write tools that finishes with **0 file changes** is not
  done: the harness pushes it up to twice to actually edit `rtl/` instead of accepting a
  text-only result.
- **Same-attempt repair rounds.** After the pipeline, if the gates still fail, a dedicated
  `editor` gets the exact findings and tries one surgical fix per round before the work is
  rolled back (`EDITOR_ROUNDS`, default 1). A tampered file can never buy a fake pass: the
  locked-file and scope audits re-run before every gate verdict.
- **Per-commit cache.** Scout and architect write their reports to `notes/<commit-sha>/`
  (`write_doc`). A commit that was already scouted spends no tokens: the scout step is
  skipped and its cached map is injected. The architect saves plan drafts there too, so on
  the same commit it EDITS them (plus the verifier's findings) instead of replanning.
- **Agent spawning.** Scout, architect and verifier can fan out with `spawn_agents(role,
  task, count)` — e.g. 20 scouts over slices of the codebase, each writing its own
  `notes/<sha>/` report. Bounded by `SPAWN_MAX` (default 6); sub-agents cannot spawn.
- **Real verification.** The golden testbench now runs a seeded 400-access soak with
  refresh-under-load, plus a data-integrity-across-refresh phase. A controller that only
  refreshes in idle, drops a request, or loses data across refresh cannot pass — the
  loop cannot declare victory on a shallow implementation anymore.
- **The finale.** A `finale` agent runs after the final gate verdict and declares where the
  loop stands: `ENDING POINT REACHED` (with what the design now satisfies) or `NOT THERE
  YET` (with the shortest remaining failures and the single next action), written to
  `notes.md` — the ending protocol every agent follows when it finishes.
- **`--loop`.** `hwloop run --loop` keeps starting new attempts past `--max-attempts`,
  picking up from the journal, until `PERFECT` (the repetition guard still halts a stuck
  loop).
- **Context compaction.** Compaction fires **only when the context is actually full**:
  once the estimated prompt crosses `MODEL_CONTEXT_TOKENS * COMPACT_TRIGGER_PCT` (or an
  absolute `CONTEXT_TOKENS`), or when the endpoint itself refuses the prompt as too long.
  The context is emptied into a compacted when/where brief (via the LLM, or a
  deterministic offline digest if `COMPACT_WITH_LLM=0`). An agent that merely repeats
  itself is **not** compacted: that restarts the cycle from GitHub (`COMPACT_ON_STALL=1`
  restores the old compact-a-repeating-agent behaviour).
- **GitHub expert is short-lived.** The push agent is a separate OS process, created only
  when a push is needed and killed immediately after, so it cannot linger and keep editing.
- **LLM preflight.** One tiny chat turn runs before any attempt is spent, so a dead
  endpoint reports a real cause instead of looking like six identical gate failures.

---

## Requirements

- Python **3.10+** (stdlib only — no third-party packages)
- [Verilator](https://verilator.org/) — lint and simulation. Use a recent one: the golden
  testbench takes a part-select of a function-call result
  (`get_ent(run_key)[idx*DQ_BITS +: DQ_BITS]`), which older parsers reject. 5.020 (the
  current Debian/Ubuntu package) fails; 5.046 works, and CI is pinned to 5.046.
- [Yosys](https://yosyshq.net/yosys/) — synthesis gate (the distro package is enough)
- An OpenAI-compatible chat endpoint with `tools` support (also works with plain
  completion servers that emit ```tool blocks)
- `gh` CLI, authenticated — optional; without it the loop uses a local bare mirror and
  the rollback semantics are identical

```bash
# Debian/Ubuntu
sudo apt install verilator yosys
# or
brew install verilator yosys
```

---

## Quickstart

```bash
git clone https://github.com/extremeblank/hw-loop.git
cd hw-loop

# 1. Point the loop at a model endpoint (or edit the gitignored .env).
export LLM_API_URL=http://localhost:3001/v1/chat/completions
export LLM_API_KEY=your-key-here
export LLM_MODEL=the-model-id-in-the-servers-own-list   # GET /v1/models

# 2. Prove the harness works without spending any LLM tokens.
python3 hwloop_cli.py selftest

# 3. Create the private target repo the agents will work in, and seed the harness.
scripts/bootstrap.sh ddr4_ctrl

# 4. See what is broken, then run the loop.
python3 hwloop_cli.py gates
python3 hwloop_cli.py run
```

`run` opens a live TUI when the terminal supports colour: `↑/↓` select an agent, `Enter`
or `1-9` read its transcript, `v` show its tool calls, `PgUp/PgDn` scroll, `q` stop.
Use `--no-ui` for plain output (logs, CI, pipes).

---

## CLI

| Command | What it does |
|---|---|
| `init [--name NAME] [--description TEXT]` | Create/link the private target repo, seed the goal contract, golden testbench and starting module |
| `run [--task TEXT] [--max-restarts N] [--repeat-max N] [--model-context-tokens N] [--compact-pct N] [--context-tokens N] [--max-compactions N] [--compact-on-stall] [--no-compact-llm] [--no-ui] [--quiet]` | Run cycles until `PERFECT` or halt |
| `gates [--attempt N]` | Run every gate once and print when/where findings |
| `agent <role> "<task>"` | Run a single agent with full tool access |
| `status` | Repo, branch, upstream, local diff and goal-contract summary |
| `context` | Show when/why compaction fires and how to retune it to your model |
| `rollback` | Discard local work, restore the latest upstream commit |
| `push` | Wake the GitHub expert once (refuses unless the journal declares a perfect run) |
| `selftest` | Validate gates, locks and repetition guards with **no LLM** |

Roles: `scout`, `architect`, `implementer`, `editor`, `linker`, `refactorer`,
`build_fixer`, `sim_debugger`, `verifier`, `chronicler` (see `agents/README.md`).

---

## Configuration

Everything is read from `hwloop/config.py` and can be overridden by environment
variables. A gitignored `.env` in this directory is used as a fallback for
`LLM_API_URL`, `LLM_API_KEY` and `LLM_MODEL`.

| Variable | Default | Meaning |
|---|---|---|
| `LLM_API_URL` | `http://localhost:3001/v1/chat/completions` | Chat completions endpoint |
| `LLM_API_KEY` | *(none — set it)* | Bearer token; omit for keyless local endpoints |
| `LLM_MODEL` | `auto` | Model id as listed by the server's `GET /v1/models` |
| `LLM_TIMEOUT` | `120` | Per-request timeout, seconds |
| `TARGET_REPO` | `repos/<name>` | The repo the agents edit |
| `LOOP_BRANCH` / `LOOP_REMOTE` | `main` / `origin` | Branch and remote the loop rolls back to |
| `MAX_ATTEMPTS` | `6` | Cycles before the loop halts |
| `AGENT_MAX_STEPS` | `24` | Tool steps per agent |
| `REPEAT_MAX_REPEATS` | `3` | Repeats before an agent is declared stuck |
| `REPEAT_PHRASE_WINDOW` | `2` | Phrases in the repeated block |
| `MAX_CYCLE_RESTARTS` | `3` | Consecutive restarted cycles before giving up |
| `CONTEXT_TOKENS` | `0` | Absolute token threshold that beats the window+percentage derivation; `0` = derive |
| `MODEL_CONTEXT_TOKENS` | `32000` | The token window of the model behind `LLM_API_URL` |
| `COMPACT_TRIGGER_PCT` | `80` | Compact once the context crosses this % of the model window |
| `MAX_COMPACTIONS` | `2` | Max times one agent's context is emptied per cycle |
| `COMPACT_ON_STALL` | `0` | `1` restores the old behaviour: also compact a repeating agent |
| `COMPACT_MODEL` | *(agent model)* | Cheaper model used only for compaction |
| `COMPACT_WITH_LLM` | `1` | `0` builds the compacted brief offline |
| `SIM_TIMEOUT` / `SYNTH_TIMEOUT` / `LINT_TIMEOUT` / `SHELL_TIMEOUT` | `420`/`240`/`240`/`120` | Gate timeouts, seconds |
| `ALLOW_SHELL` | `1` | `0` removes `run_shell` from agent tools |
| `HWLOOP_SCRATCH` | `.scratch` | Build and experiment scratch dir |

---

## Repository layout

```
hwloop_cli.py            command-line entry point
llm_client.py            OpenAI-compatible chat + tool-call parsing + context compaction
architect_expert.py      earlier one-shot expert prototypes: kept, but not used by the
verifier_expert.py       loop (they are still in the lock list in hwloop/config.py)
runner.py, skill_loader.py
hwloop/
  orchestrator.py        the loop: fetch → pipeline → audit → gate → publish/rollback
  roster.py              the ten roles: goal, tool set, budgets, system prompt
  agent_runtime.py       one agent's tool loop, stall detection, compaction, restart
  tools.py               read/write/edit/grep/shell/git tools + permission enforcement
  gates.py               LINT · SIM · SYNTH · GOAL, and what "PERFECT" means
  simulator.py           builds and runs the golden testbench, parses its grammar
  findings.py            Finding model: stage, attempt, file:line, cycle, fix hint
  goal.py                goal-contract check (params, ports, markers, modules)
  git_ops.py             fetch / commit / rollback-to-upstream
  github_expert.py       short-lived push process, refuses anything not declared perfect
  journal.py             LOOP_JOURNAL.md, the single audit trail
  repetition.py          phrase- and tool-call-loop detection
  context_compactor.py   context budget, LLM or offline brief
  console.py             live TUI dashboard
  display.py, config.py  presentation and the single permission model
goals/                   goal contract: DDR4-3200 16 GiB spec, goal.json, acceptance protocol
templates/rtl/           the deliberately incomplete starting controller
templates/tb/            the golden acceptance testbench (locked)
tests/reference/         a known-good controller used by `selftest`
agents/README.md         roster, tool sets, rules every agent follows
skills/                per-role skill notes
scripts/bootstrap.sh     create the private target repo + seed the harness
```

`repos/`, `.scratch/` and `.env` are gitignored. `repos/ddr4_ctrl` is a **separate**
repository (the loop's ending point); `repos/litedram`, `repos/openlane2`,
`repos/UberDDR4` and `repos/vortex` are upstream reference clones, not part of this repo.

---

## Retargeting the loop

The DDR4 specifics live in data, not in the loop:

1. Rewrite `goals/goal.json` (module name, `rtl_globs`, params, required ports) and
   `goals/DDR4_16GB_3200.md` for your design.
2. Replace `templates/tb/` with your golden testbench and keep the output grammar in
   `goals/ACCEPTANCE_PROTOCOL.md`.
3. Put a deliberately incomplete starting design in `templates/rtl/`.
4. Change `DEFAULT_TASK` in `hwloop/orchestrator.py`, plus the lint/synth top-module
   names in `hwloop/gates.py` and the `FORBIDDEN_MODULES` / lock list in
   `hwloop/config.py`.
5. `python3 hwloop_cli.py init --name your_design && python3 hwloop_cli.py selftest`.

---

## Validation

`selftest` needs no LLM and no network — it proves the harness catches a bad design and
accepts a good one, that locked paths and path escapes are refused, that the repetition
guards fire without false positives, and that compaction empties an over-full context:

```bash
python3 hwloop_cli.py selftest
```

CI runs exactly this on every push (`.github/workflows/selftest.yml`), inside the
official `verilator/verilator:v5.046` image for the reason above.

---

## License

MIT — see `LICENSE`.
