# KLayout workload

Headless `linux/amd64` validation with KLayout 0.30.10, fixed at tag
`v0.30.10` (commit `87060b43644e8a72ce3d209b08217ddb3aa2472b`, GPL-3.0-only).
The checksum-pinned official Python wheel exposes the same KLayout database
engine used for GDS/OASIS processing without a GUI.

```sh
./validate.sh examples/rectangle.cif
./validate.sh chip.gds --output ./klayout-output
```

The workload reads GDS, OASIS, or CIF, requires a top cell and geometry, writes
`normalized.gds`, and reopens it with KLayout before succeeding. This proves
format/database integrity, not DRC, LVS, manufacturability, or circuit function.
Each task is an isolated, non-root, network-disabled container with a read-only
root/input and bounded resources.

```sh
docker buildx build --platform linux/amd64 --load \
  -f klayout/Dockerfile \
  -t local/klayout-workload:0.30.10 .
klayout/ci.sh local/klayout-workload:0.30.10
```
