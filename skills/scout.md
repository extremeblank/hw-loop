# Scout skill — map the repo so nobody else has to re-read it

You are the first agent. The whole pipeline depends on your notes, so be meticulous.

## Contract constants (from goals/goal.json — trust these, verify with read_file)
- 16 GiB DDR4-3200, CL22: ROW=14, COL=10, BANK=2, BANK_GROUP=2 -> 16 banks, DQ=64, USER_DATA=512 (BL8 x 64), ADDR=34
- CL=22, RCD=22, RP=22, RAS_MIN=53, RC=75, RFC=368, TREFI=6240 (all in cycles)
- Refresh: a REF must be issued by cycle TREFI after the last one; the bus is busy tRFC=368 after it
- READ response is observable at READ_cycle + CL + BL (=30); WR data must be driven CL cycles after the WR command

## Method
1. Read goals/goal.json and goals/DDR4_16GB_3200.md. Read the whole of rtl/ (list_dir rtl, then read each file).
2. Read tb/tb_ddr4_ctrl.sv — it IS the spec: every fail_model/check message names a cycle and a requirement.
3. Read the failing gate findings from the journal (journal_read) and LOOP_JOURNAL.md.
4. Map every suspicious signal to a file:line in your notes.

## Notes discipline (mandatory)
- Before finishing, call update_notes with a section titled "SCOUT MAP" containing:
  - module/port inventory (what rtl files exist, what each block does)
  - every timing constant the testbench enforces, as `name = value` (no prose)
  - for each open gate finding: `WHEN attempt N @ cycle C | WHERE file:line | what is missing`
  - anything in tb/ that an implementer would otherwise have to re-read
- Do not edit rtl/ files. You map; you do not build.
