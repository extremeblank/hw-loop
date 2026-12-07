# ENDING POINT — `ddr4_ctrl`: 16 GiB DDR4-3200 controller

This file is the **finish line** for the agent loop. The loop is not allowed to move on to
any other task, and nothing is pushed to GitHub, until `rtl/ddr4_ctrl.sv` satisfies this
spec **perfectly** (lint + simulation + synthesis + acceptance: zero warnings, zero hacks).

It is harness-owned. Agents may read it; agents may **not** edit it (see `FORBIDDEN_PREFIXES`
in `runner.py`).

---

## 1. Device being driven

| Item | Value | Source |
|---|---|---|
| Module | one 16 GiB DDR4 UDIMM, single rank | user requirement |
| Speed bin | DDR4-3200 (PC4-25600) | user requirement |
| Data rate | 3200 MT/s | 3200 transfers/s |
| Memory clock `MCLK` | 1600 MHz | DDR = double data rate |
| `tCK` | 0.625 ns | `1 / 1600 MHz` |
| Rank data width | 64 bits (8 x8 chips) | single-rank UDIMM |
| Density per chip | 16 Gbit | `16 GiB / 8 chips` |
| Burst length `BL` | 8 | fixed for DDR4 x8, `BC` disabled |
| Banks | 16 = 4 bank groups x 4 banks | DDR4 16 Gbit array |
| CAS latency bin | CL22 | the standard DDR4-3200 bin |

### Geometry derivation (this is exactly what the acceptance testbench checks)

```
16 GiB            = 2^34 bytes                       (the byte address space)
bytes per column  = 64-bit rank x BL8                = 64 bytes  = 2^6
columns           = 1024                             = 2^10  -> COL_BITS  = 10
bytes per row     = 1024 x 64                        = 64 KiB  = 2^16
rows per bank     = 16384                            = 2^14  -> ROW_BITS  = 14
banks             = 16  (4 BG x 4 banks)             = 2^4   -> BANK_BITS = 2, BG_BITS = 2
check             = 2^6 x 2^10 x 2^14 x 2^4          = 2^34  = 16 GiB   [OK]
```

Byte-address decode used by this harness (bit 0 = LSB):

```
req_addr[5:0]    byte inside the 64-byte column burst (must be 0: requests are 64-byte aligned)
req_addr[15:6]   col[9:0]
req_addr[29:16]  row[13:0]
req_addr[31:30]  bank[1:0]
req_addr[33:32]  bank_group[1:0]
```

> Bank / bank-group placement in the address is a harness choice, fixed by this spec so the
> acceptance testbench has something exact to compare against. Real DIMMs interleave these bits
> and add the 8 physical chips below `col`; that is out of scope for this module.

### Timing constants (memory-clock cycles, `tCK = 0.625 ns`)

| Param | Cycles | ns | Note |
|---|---|---|---|
| `CL` | 22 | 13.75 | DDR4-3200 CL22 bin |
| `RCD` (`tRCD`) | 22 | 13.75 | ACT -> CAS |
| `RP` (`tRP`) | 22 | 13.75 | PRE -> next ACT |
| `RAS_MIN` (`tRAS` min, 16 Gbit) | 53 | 33 | ACT -> PRE |
| `RC` (`tRC`) | 75 | 46.9 | `RAS_MIN + RP` |
| `RFC` (`tRFC1`, 16 Gbit) | 368 | 230 | refresh stall |
| `TREFI` | 6240 | 3900 | refresh interval, normal temperature range |
| `CWL` | 22 | 13.75 | **harness convention**: write data launched `CL` cycles after WR |

`CL`, `RCD`, `RP`, `RAS_MIN` and `RFC` are the DDR4-3200 binning values for a 16 Gbit device.
`tRRD`, `tCCD`, `tFAW` and DLL train-up are **deliberately out of scope** — the acceptance
testbench never checks them, so do not try to "fix" them by touching the testbench.

---

## 2. Required module interface

`rtl/ddr4_ctrl.sv` must contain module `ddr4_ctrl` with **at least** these parameters and
ports (exact names, checked statically by `goal.py`). Extra ports/params are allowed only if
they are actually used.

Parameters:

```
DENSITY_GIB      = 16
ADDR_BITS        = 34
ROW_BITS        = 14
COL_BITS        = 10
BANK_BITS       = 2
BANK_GROUP_BITS = 2
DQ_BITS         = 64
USER_DATA_BITS  = 512           // one 64-byte burst per request
BL              = 8
CL = 22  RCD = 22  RP = 22  RAS_MIN = 53  RC = 75  RFC = 368  TREFI = 6240
```

Ports:

```
input  logic                     clk, rst_n
input  logic                     req_valid, req_write
input  logic [33:0]              req_addr
input  logic [511:0]             req_wdata
output logic                     req_ready
output logic                     rsp_valid
output logic [511:0]             rsp_rdata

output logic                     cs_n, act_n, ras_n, cas_n, we_n
output logic [1:0]               bank
output logic [1:0]               bank_group
output logic [13:0]              row
output logic [9:0]               col

output logic [63:0]              dq_o
output logic                     dq_oe
input  logic [63:0]              dq_i
```

Command encoding on the active-low pins (JEDEC DDR4). `cs_n = 0` while a command is being
issued, `cs_n = 1` when the bus is idle:

| Command | `ras_n` | `cas_n` | `we_n` | `act_n` |
|---|---|---|---|---|
| ACTIVATE | 0 | 1 | 1 | 0 |
| READ | 1 | 0 | 1 | 1 |
| WRITE | 1 | 0 | 0 | 1 |
| PRECHARGE | 0 | 1 | 0 | 1 |
| REFRESH | 0 | 0 | 1 | 1 |
| DES (idle) | 1 | 1 | 1 | 1 |

`act_n` is asserted low **only** during ACTIVATE.

## 3. Required behaviour (the acceptance testbench enforces every bullet)

1. **Handshake.** A request is accepted on a cycle where `req_valid && req_ready`. Once the TB
   asserts `req_valid` it holds it until accepted; the DUT must never silently drop or duplicate
   an accepted request. Backpressure (`req_ready = 0`) is legal and encouraged.
2. **Decode.** Each accepted request drives ACTIVATE with the spec `row`/`bank`/`bank_group` and
   READ/WRITE with the spec `col`.
3. **Sequence.** For a bank that is closed or holds a different row:
   `ACTIVATE -> wait RCD -> READ/WRITE -> wait until tRAS satisfied -> PRECHARGE -> wait RP`.
   A bank may be reused (no ACT/PRE) while it still holds the required row.
4. **Bursts.** 8 beats on the 64-bit `dq_o`/`dq_i`, beat 0 = `req_wdata[63:0]`.
   `dq_oe = 1` only during the 8 write beats. Write beats launch `CWL = CL` cycles after the
   WRITE command; read data arrives `CL` cycles after the READ command.
5. **Read response.** `rsp_valid` for exactly 1 cycle, `CL` cycles after that request's READ
   command, carrying the data that was at that address.
6. **Refresh.** Issue at least one REFRESH every `TREFI` cycles, honour `RFC` (no other command
   inside the refresh window), and never refresh while a bank is open — precharge first.
7. **Reset.** `rst_n` is synchronous. While `rst_n = 0`, every DDR4 output must be in the DES
   safe state (`cs_n = act_n = ras_n = cas_n = we_n = 1`, `dq_oe = 0`) and `req_ready = 0`.
8. **Combinational completeness.** Every output is driven every cycle; no inferred latch, no
   `X`/`Z` on any output or internal state.
9. **No bus contention.** The DUT and the DRAM model are never driving `dq` at the same time.

## 4. What "PERFECT" means before any progress or push

`runner.py` commits / pushes / advances only when **all** of these are true in the same attempt:

1. `verilator --lint-only -Wall` over all `rtl/**.sv` — exit 0, **zero warnings**.
2. `simulator.py` golden acceptance run — exit 0, prints `ACCEPTANCE: PASSED checks=N` with
   `N >= 24`, and prints **zero** `[CHECK-FAIL]` lines.
3. `yosys` synthesis — exit 0, no inferred latch, no warning lines.
4. `goal.py` static contract — module name, every parameter value above, every port above.
5. Scope — only files under `rtl/` or `src/` changed; no harness-owned file touched by agents.
6. No workaround markers in RTL: `verilator lint_off`, `-Wno-`, `TODO`, `not implemented`,
   `placeholder`, `hack`, `dummy`, and no RTL module named `tb_ddr4_ctrl`, `ddr4_model` or
   `ddr4_sram_model`.

Note: 16 GiB does not fit a 32-bit `int unsigned`, so density is declared as `DENSITY_GIB = 16`
and the byte address space is `ADDR_BITS = 34`.

Anything less is a **failure**: the run is rolled back to the latest GitHub commit, the failure
is written to `LOOP_JOURNAL.md` with *when* and *where*, and nothing is pushed.

## 5. Loop end conditions

- `GOAL ACHIEVED` — section 4 passes **and** `goal.py` reports the contract satisfied. The loop
  commits, journals it, wakes the GitHub expert exactly once to push, then exits 0.
- `HALT` — `MAX_ATTEMPTS` (default 6) exhausted without perfection. Nothing is pushed, the loop
  exits non-zero, and the journal holds the full when/where history for a human to continue.
- `CYCLE RESTART` — an agent that repeats the same **one or two phrases** (or re-issues the
  identical tool call with no file change in between) `REPEAT_MAX_REPEATS` times in a row is
  declared stuck. Its context is first **emptied and replaced by a compacted brief** (the way an
  editor's `/compact` works: online via `COMPACT_MODEL`, or an offline digest of the real tool
  calls and failures) and the agent starts again from it with `COMPACTED_STEPS` steps. If the
  compacted life also stalls, the cycle is cut short immediately: the rest of the pipeline is
  skipped, the gates are not run, the work is rolled back to the latest GitHub commit, and the
  cycle starts over with the stall recorded in `LOOP_JOURNAL.md` as a `LOOP` finding.
  `MAX_CYCLE_RESTARTS` (default 3) restarted cycles in a row ends the run as `HALT`.
- `CONTEXT OVERFLOW` — independently of repetition, an agent whose context passes
  `CONTEXT_TOKENS` (default 9000 estimated tokens) has its context compacted before the next
  turn, so a full window never becomes the reason it starts thrashing.
- There is no "good enough" third outcome. Partial work is rolled back, never carried forward.
