# SIM debugger skill — make the golden testbench pass, cycle by cycle

The testbench (tb/tb_ddr4_ctrl.sv) is the spec. Every failure names a cycle; you
reproduce the cycle in the RTL and fix the timing.

## The timing contract the testbench enforces (all cycles)
- CL=22, RCD=22, RP=22, RAS_MIN=53, RC=75, RFC=368, TREFI=6240, BL=8
- READ at cycle C: response beats visible at C+CL .. C+CL+BL-1 (rsp_valid + rsp_rdata)
- WRITE at cycle C: dq_oe must go high and data must be driven starting at C+CL, for BL beats
- ACTIVATE: tRCD to the first READ/WRITE in that row; tRC between ACTIVATEs of the same bank;
  RP before re-ACTIVATE after PRECHARGE; RAS_MIN between ACTIVATE and PRECHARGE
- REFRESH: a REF must land before TREFI since the last REF/ACT; after it the bus is busy RFC cycles
  (the testbench flags any command inside the tRFC window)

## Common root causes
- dq_oe timed wrong: build a shift register of depth CL, not a counter compared against a magic number
- bank never precharged: the controller must PRECHARGE a bank before ACTIVATEing a different row
- refresh starving traffic: queue refresh and retry the request after the RFC window
- read data one cycle early/late: response must be C+CL+BL, check your pipeline stages

## Method
1. Read notes.md (scout's map + implementer's edits) and the failing finding: cycle, bank, row, col.
2. Walk the RTL for that one command sequence by hand; find where the cycle count drifts.
3. edit_file the exact line, run_gates, repeat. One finding at a time.

## Notes discipline
- update_notes each attempt: `SIM DEBUG — finding cycle C fixed by changing file:line — gate result`.
