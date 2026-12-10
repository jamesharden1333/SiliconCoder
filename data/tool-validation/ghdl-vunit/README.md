# GHDL + VUnit workload

This workload compiles VHDL-2008 with GHDL in an isolated,
one-task-per-container execution. It accepts one `.vhd`/`.vhdl` file or a
directory containing the complete source set. Compilation is the default and
does not require a VUnit test. Explicit `--run-tests` additionally runs
submitted VUnit tests; the image never generates tests or executes mounted
Python drivers such as `run.py`.

## Fixed software and provenance

- GHDL `6.0.0`, GCC backend, release tag `v6.0.0`, commit
  `e589c698c351369ac5bcfe7abe1f1152ac5d4727`, GPL-2.0-only.
- Official GHDL base `ghdl/ghdl:6.0.0-gcc-ubuntu-22.04`, pinned to the
  linux/amd64 digest
  `sha256:e7d8f3fb590a6641f76d90cf2a5be3e2946cb73f30f285e3d155e6a9e3080b5b`.
- VUnit `4.7.0`, release tag `v4.7.0`, commit
  `62c904db092f64ac8c334af48c35eb8b8c96edb4`, MPL-2.0. The PyPI source
  archive is pinned by SHA-256
  `a25fb991babd2ea851966e0dbdc5f4d8f649ab3e650e3012983b29fd5d18f22d`.
  Its required `colorama==0.4.6` runtime dependency and legacy
  `setuptools_scm==2.1.0`/`wheel==0.37.1` build dependencies are version/hash
  pinned too.
- VUnit redistributes OSVVM and JSON-for-VHDL components under Apache-2.0;
  consult the upstream VUnit license for the complete notices.

Upstream references: [GHDL release](https://github.com/ghdl/ghdl/releases/tag/v6.0.0),
[GHDL documentation](https://ghdl.github.io/ghdl/),
[VUnit release](https://github.com/VUnit/vunit/releases/tag/v4.7.0), and
[VUnit documentation](https://vunit.github.io/).

## Build

Run from the repository root:

```bash
docker buildx build \
  --platform linux/amd64 \
  --load \
  -f ghdl-vunit/Dockerfile \
  -t local/ghdl-vunit-workload:6.0.0-4.7.0 \
  .
```

The build runs a real GHDL compile and VUnit simulation. The base is a trusted,
fixed-version binary image, so no compiler toolchain is added to rebuild GHDL.
Python remains a runtime dependency because VUnit is a Python test framework.
The GCC backend is intentional: VUnit 4.7.0 recognizes GHDL 6.0.0's
`GCC ... code generator` version string, while GHDL 6.0 changed the mcode
banner to an unrecognized `mcode JIT code generator` form.

On a macOS ARM host the image still targets `linux/amd64`, so Docker Desktop
uses emulation. Proxy build arguments can be passed to BuildKit when required;
do not store proxy credentials in this directory or in the image.

## Validate a local project

```bash
cd ghdl-vunit
./validate.sh ./examples/counter
```

No top-level entity flag is required. The fixed VUnit driver resolves source
dependencies and invokes compile mode. Testbenches may be present and are
compiled but not executed by default. To run submitted VUnit tests explicitly:

```bash
./validate.sh ./examples/counter --run-tests
```

The default call creates and prints a unique output directory. It streams
diagnostics to the terminal and intentionally does not create `workload.log`:

```text
counter-ghdl-vunit-output-<timestamp>-<pid>/
├── result.json
├── workload-result.json
├── case-results.jsonl
└── native/case-000000/
    ├── compile.log
    ├── xunit.xml             # only with --run-tests
    ├── vunit.log             # only with --run-tests
    └── vunit-output/
```

Use an explicit empty directory when a persistent wrapper log is wanted:

```bash
./validate.sh ./examples/counter --output ./ghdl-vunit-output
```

This adds `workload.log` and sets `result.json.log` accordingly. A non-empty
explicit directory is rejected with exit code 73. Other common codes are 64
for invalid usage, 65 for unsupported input, and 66 for missing input.

Select a published or locally tagged image without editing the script:

```bash
export GHDL_VUNIT_WORKLOAD_IMAGE='local/ghdl-vunit-workload:<version>-<commit>-amd64'
./validate.sh ./examples/counter
```

The variable may instead be stored as an unquoted entry in the shared `.env`:

```dotenv
GHDL_VUNIT_WORKLOAD_IMAGE=local/ghdl-vunit-workload:<version>-<commit>-amd64
```

Each invocation starts exactly one `docker run --rm` with no network, a
read-only root filesystem and input, dropped capabilities, no-new-privileges,
the calling UID/GID, 2 CPUs, 1 GiB memory, 128 PIDs, and a bounded no-exec
`/tmp`. `GHDL_VUNIT_TIMEOUT_SECONDS` defaults to 300 and accepts 1–3600.

## Acceptance and publication

```bash
ghdl-vunit/ci.sh \
  local/ghdl-vunit-workload:6.0.0-4.7.0
```

The suite checks the manifest, embedded smoke, valid and invalid inputs,
downstream XML parsing, all common `validate.sh` cases, and two concurrent
isolated tasks.

Default passing means that all supplied VHDL sources compile. With
`--run-tests`, submitted VUnit tests must also pass. Neither mode proves
untested RTL behavior.
