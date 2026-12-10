# Yosys Script Fixture

Fixture ID: `yosys-script-basic-v1`.

The harness provides immutable `design.v`. It defines module `top` plus a
`datapath` child. The design contains hierarchy, sequential logic, a 16x8
memory, a mux, addition, and multiplication so synthesis scripts can exercise
the common `hierarchy`, `proc`, `opt`, `fsm`, `memory`, `techmap`, `abc`,
`select`, `stat`, and write-back flows. The student delivers only `answer.ys`.
The validator runs `yosys -s answer.ys` from the directory that contains both
files and requires a zero exit status plus a non-empty execution log.
