# OpenFOAM workload

This workload fixes the OpenFOAM Foundation release package at OpenFOAM 14,
package version `20260714` and SHA-256
`901e23926da833f0515969c563b258639ffbdee7f26270452c3384b3f689d30f`.
The development repository is provenance and coding guidance; production tasks
do not follow its moving `master` branch.

```sh
./validate.sh examples/cavity
./validate.sh my-case --output ./openfoam-output
```

The input is a serial `incompressibleFluid` case. The workload rejects dynamic
code, external include/function directives, symlinks and custom libraries,
runs `blockMesh` and `foamRun`, then preserves and re-parses the final `U` field.
Passing proves the case meshed and completed this bounded numerical run. It does
not establish mesh independence, convergence quality, experimental agreement,
physical correctness, or parallel scalability.

The default timeout is 300 seconds and can be set from 1 to 3600 seconds with
`OPENFOAM_TIMEOUT_SECONDS`. The default invocation reports diagnostics on
stdout/stderr without keeping a log; `--output` also writes `workload.log`.

```sh
docker buildx build --platform linux/amd64 --load \
  -f openfoam/Dockerfile \
  -t local/openfoam-workload:14.20260714 .
openfoam/ci.sh local/openfoam-workload:14.20260714
```
