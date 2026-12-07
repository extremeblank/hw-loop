# ACCEPTANCE PROTOCOL (locked contract between `tb/` and `hwloop/simulator.py`)

Both sides must follow this exactly. Agents may not edit `tb/` or this file.

## Build

```
verilator --binary --timing --main -Wall --assert \
    --top-module tb_ddr4_ctrl \
    -M <scratch> -o hwloop_sim \
    rtl/**/*.sv tb/tb_ddr4_ctrl.sv
```

Any Verilator warning is a **build error** (`-Wall` without `-Wno-fatal`).

## Testbench output grammar

| Line | Meaning |
|---|---|
| `ACCEPTANCE: PASSED checks=<n>` | every check passed; `<n>` counts verified items |
| `ACCEPTANCE: FAILED checks=<n> failures=<m> reason=<slug>` | at least one failure |
| `[CHECK-FAIL] cycle=<n> <detail>` | one failed check; **must** carry `cycle=<n>` |
| `[MODEL-FAIL] cycle=<n> <detail>` | DDR4 protocol / timing violation seen by the DRAM model |
| `[INFO] cycle=<n> <detail>` | progress reporting, never counted as failure |

Every `[CHECK-FAIL]` / `[MODEL-FAIL]` line must also state the offending signal(s) and the
expected vs actual value, so the next agent pass can locate the bug.

## Simulator parsing

- `Finding.stage = SIM`, `Finding.file` = the testbench file (failures are described there),
  plus the DUT file named in the detail if any.
- `Finding.when` = `attempt <k> @ cycle <n>`.
- `checks` is compared against `min_checks` from `goals/goal.json`; a testbench that verifies
  fewer items than required is itself a failure (blocks "vacuously passing" runs).
- Exit code 0 **and** a `PASSED` line are both required.

## Golden testbench must verify at least

reset safe state, geometry decode for every address field (bg / bank / row / col), write-read
data round trip, `rsp_valid` latency `== CL + BL`, single-cycle `rsp_valid`, ACT-before-CAS,
`tRCD` respected, `tRAS` respected before PRECHARGE, `tRP` respected before re-ACT, PRECHARGE
actually issued, `dq_oe` window exactly `BL` beats, no bus contention, refresh issued within
`TREFI`, `tRFC` honoured, no request lost under backpressure.
