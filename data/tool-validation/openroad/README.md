# OpenROAD workload

使用 ORFS 26Q2 固定镜像中的 OpenROAD 与 Nangate45 平台。输入工程必须包含 `run.tcl`，用于验证独立的 OpenROAD Tcl/物理设计操作。它不同于 `openroad-flow`：本 workload 不自动执行完整 RTL-to-GDS 流程。

```bash
docker build --platform linux/amd64 -f openroad/Dockerfile -t local/openroad-workload:orfs-26Q2 .
OPENROAD_WORKLOAD_IMAGE=local/openroad-workload:orfs-26Q2 ./openroad/validate.sh openroad/examples/basic
./openroad/ci.sh local/openroad-workload:orfs-26Q2
```
