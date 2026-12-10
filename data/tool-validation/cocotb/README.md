# cocotb workload

This workload runs project-contained cocotb tests with cocotb `2.0.1`,
cocotbext-axi `0.1.28`, and Icarus Verilog `12.0` on `linux/amd64`.

The versions are fixed to [cocotb v2.0.1](https://github.com/cocotb/cocotb/releases/tag/v2.0.1)
(commit `c3a029ab60745a2115bad465b1bdb763fae8255f`, BSD-3-Clause) and
[cocotbext-axi v0.1.28](https://github.com/alexforencich/cocotbext-axi/releases/tag/v0.1.28)
(commit `1c0365e261dc5563f7eabb7fd327f2b9dee895de`, MIT). Python wheels and
the Ubuntu base are SHA-256 pinned. The
[cocotb-series tutorial](https://github.com/m-tosch/cocotb-series) is recorded
at commit `2c870d5a6b8c8bb5d79c14b27c656e640b5790cb` as a reference only; it
has no release tag and is not copied into the image.

## Input protocol

Pass one directory containing `project.json`, HDL sources, and test modules:

```json
{
  "schema": "zhiman.eval/cocotb-project/1.0",
  "top": "stream_loopback",
  "language": "systemverilog",
  "sources": ["stream_loopback.sv"],
  "testModules": ["test_stream_loopback"]
}
```

No `--top` flag is needed because project scope belongs in the input. Paths
must stay inside the directory. Unlike compiler-only workloads, cocotb must
execute the supplied Python test modules. They run only inside the isolated
container: network disabled, read-only root/input, all capabilities dropped,
no-new-privileges, caller UID/GID, 2 CPUs, 1 GiB memory, 128 PIDs, bounded
tmpfs, and a 300-second default timeout.

```bash
docker buildx build --platform linux/amd64 --load \
  -f cocotb/Dockerfile \
  -t local/cocotb-workload:2.0.1-0.1.28 .

cd software-validation
./cocotb/validate.sh ./cocotb/examples/stream-loopback
./cocotb/validate.sh ./cocotb/examples/stream-loopback --output ./cocotb-output
```

The primary artifact is `native/case-000000/results.xml`, parsed before success
is returned. Default output streams diagnostics and has no wrapper
`workload.log`; explicit output adds it. Passing proves only the behavior
covered by the supplied cocotb tests.

Run `ci.sh <built-image>` locally before submitting a change. GitHub Actions
does not build, test, or publish this workload. When publication is authorized,
log in to Harbor locally, push the exact image that passed acceptance, and
verify its remote digest.
