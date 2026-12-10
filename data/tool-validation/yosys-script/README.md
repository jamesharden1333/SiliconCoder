# Yosys Script Validation

This route validates a student `answer.ys` against the immutable
`yosys-script-basic-v1` fixture. The project directory contains `design.v` and
`answer.ys`. Validation executes `yosys -s answer.ys` in an isolated container
and requires a zero exit status plus a non-empty `yosys.log`.
Regular files generated beside `answer.ys` are copied into the validation
output directory, so a Blueprint can declare deterministic netlist, RTLIL,
JSON, or statistics artifacts produced by the script.

```bash
./yosys-script/validate.sh path/to/project --output path/to/output
```
