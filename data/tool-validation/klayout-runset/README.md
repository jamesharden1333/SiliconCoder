# KLayout runset workload

Headless `linux/amd64` EXECUTION validation with the official KLayout 0.30.10
application (Ubuntu-24 package). The image extends the layout
`klayout-workload` base pinned at
`sha256:f89130b2e2865143c6adc7cee3b130cb81fb6e712d8913f1fc89b941cc8f57f6`
and adds the `klayout` CLI, so DRC decks, LVS decks, Ruby scripts, and pya
macros all run through `klayout -b -r`.

```sh
./validate.sh examples/minimal.drc
./validate.sh met1.drc --output ./klayout-runset-output
```

The workload executes the submitted runset against fixed harness inputs with
the output directory as working directory. Questions name the inputs
explicitly: the layout is `input.oas` (METAL1 axis-aligned rectangle plus a
45-degree rotated square, METAL2 rectangle, and a minimal CMOS inverter on
ndiff/pdiff/poly/metal1 with port labels) and the matching netlist is
`schematic.cdl` (CMOS inverter, ports A/Y/VDD/VSS). The runner copies both
into the working directory before execution, so decks can read them by these
canonical names. A run passes when `klayout` exits 0: this proves the deck
parses, every API call resolves, and the script runs to completion against
real layout data. It does not prove rule semantics, and DRC `report(...)`
artifacts are not captured in pure batch mode. Each task is an isolated,
non-root, network-disabled container with a read-only root/input and bounded
resources.

```sh
docker buildx build --platform linux/amd64 --load \
  -f klayout-runset/Dockerfile \
  -t local/klayout-runset-workload:0.30.10 .
klayout-runset/ci.sh local/klayout-runset-workload:0.30.10
```
