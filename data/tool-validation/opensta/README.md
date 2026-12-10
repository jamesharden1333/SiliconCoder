# OpenSTA workload

使用 ORFS 26Q2 固定镜像中的 OpenSTA 与 Nangate45 库。输入工程必须包含 `run.tcl`，由工程自行读取网表、Liberty 和 SDC，并输出时序报告。它验证静态时序脚本可执行，不做布局布线。

```bash
docker build --platform linux/amd64 -f opensta/Dockerfile -t local/opensta-workload:orfs-26Q2 .
OPENSTA_WORKLOAD_IMAGE=local/opensta-workload:orfs-26Q2 ./opensta/validate.sh opensta/examples/basic
./opensta/ci.sh local/opensta-workload:orfs-26Q2
```
