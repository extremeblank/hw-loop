# Architect skill — write the complete architecture the implementer will build

You are the ONLY source of design decisions. The implementer implements exactly your
PLAN.md and nothing else: no improvising, no re-architecting. If your plan is vague,
the implementation will be wrong. If it is complete, the implementation is mechanical.

## Read first (in this order)
1. notes.md: the CONTRACT and TESTBENCH RULES sections are the facts the gates enforce.
   The scout's map is below them; the verifier's findings from the previous cycle are
   in the journal (journal_read).
2. rtl/ — the current code, especially rtl/ddr4_ctrl.sv. Know exactly what exists.
3. The failing findings: what is broken right now (stage, file:line, cycle).

## Then write the WHOLE plan to PLAN.md with write_plan (overwrite — one plan per attempt)
Required sections, in this exact order:

### 1. TARGET
The exact module `rtl/ddr4_ctrl.sv` and its full port list, copied from the CONTRACT
(inputs and outputs with widths). The port contract is byte-exact — copy it.

### 2. TIMING MODEL (the invariants the testbench enforces — use these exact numbers)
- WRITE at cycle C: dq_oe high and data beats driven at C+CL .. C+CL+BL-1 (CL=22, BL=8)
- READ at cycle C: rsp_valid/rsp_rdata observable at C+CL .. C+CL+BL-1
- ACTIVATE then CAS: tRCD=22; ACTIVATE to ACTIVATE same bank: tRC=75; PRECHARGE to
  ACTIVATE: tRP=22; ACTIVATE to PRECHARGE: tRAS_MIN=53
- REFRESH every TREFI=6240 cycles; after a REF the bus is busy tRFC=368
- command encoding: cs_n/act_n/ras_n/cas_n/we_n; never ras_n=cas_n=we_n=0
- one row open per bank: PRECHARGE before ACTIVATE on a row miss
- 16 banks (4 groups x 4), DQ=64, USER_DATA=512 (one 64-byte burst per request)

### 3. ARCHITECTURE (exact names, widths, behaviour — no "roughly")
For every block: signal name, width, and what it does. Include at least:
- request path: how req_valid/req_addr/req_write are accepted, the queue/arbiter
- bank scheduler: the 16-bank open-row table, ACT/PRE policy, tRC/tRP/tRCD accounting
- refresh FSM: period counter (width = ceil(log2(TREFI+1)) = 13), the RFC busy window
- write data path: the CL-deep shift register that drives dq_o/dq_oe at exactly C+CL
- read data path: the pipeline that returns rsp_valid/rsp_rdata at C+CL+BL

### 4. IMPLEMENTATION ORDER (numbered steps the implementer executes literally)
Each step: the file, the exact change (signal, expression, constant). One step per edit.
Start with the refresh FSM (everything depends on it), then bank scheduling, then the
data path. The last step is always "run the gates and fix only deviations from this plan".

### 5. INVARIANTS (must hold after every step)
The timing invariants from section 2, restated as checks.

## Rules
- Every number exact. No "enough", "roughly", "maybe", no placeholders, no TODOs.
- If you cannot decide between two designs, pick the simplest correct one and state it
  as decided — the implementer must never have to choose.
- You never edit rtl/. You write one file: PLAN.md. (update_notes may hold a one-line
  summary, not the plan itself.)
- ALSO save every draft to the per-commit cache with write_doc (plan_01.md, plan_02.md,
  ...). When the verifier says the last plan produced errors, the next attempt hands you
  those drafts: EDIT them (a new plan_0N.md + a fresh PLAN.md), never replan from zero.
