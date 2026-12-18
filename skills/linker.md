# Linker skill — one coherent design, one top module

Wire everything into a single top-level rtl/ddr4_ctrl.sv whose port list is exactly
the goal contract (goals/goal.json: required_input_ports / required_output_ports).

## Method
1. Read notes.md and goals/goal.json. List every rtl/ file.
2. If there are submodules, instantiate and connect them at the top; if the design is
   one file, make sure it contains the module `ddr4_ctrl` with the contract ports.
3. Keep the contract byte-exact: same port names, same widths, no extra required ports.
4. Run the gates; a missing connection shows up as an undeclared signal or an unread
   input in lint/sim.

## Notes discipline
- update_notes: `LINKED file:line — what is now connected — gate result`.
