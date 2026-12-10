# Yosys synthesis workload

The Dockerfile builds the workload on Ubuntu with a checksum-pinned public OSS CAD Suite distribution for Linux/amd64. Run `validate.sh design.v --output results` with the locally built image, or install `yowasp-yosys` and set `YOSYS_ENGINE=yowasp-yosys` for the WebAssembly backend. The validator synthesizes the design and checks the resulting netlist.

## 输入与输出

默认读取 `/workspace/input/run.json` 和 `/workspace/input/dataset/`。run plan 示例：

```json
{
  "schema": "zhiman.eval/yosys-run/1.0",
  "benchmark": "yosys-synthesis",
  "cases": [
    {"caseId": "counter-verilog", "source": "counter.v", "top": "counter"}
  ]
}
```

`source` 必须是 dataset 目录内的 `.v` 或 `.sv` 相对路径；`.sv` 使用 `read_slang`。
`top` 可选：省略时校验并综合文件中的全部模块，提供时仅综合指定模块层次。每个 case
依次执行 `hierarchy -check`、`synth`、`check -assert` 和 `write_verilog`。默认超时
120 秒，可用 `YOSYS_TIMEOUT_SECONDS` 调整到 1–3600 秒。

该路径只证明代码可被固定版本 Yosys 接受并完成综合，不生成 testbench、oracle 或功能
等价断言。成功结果标记为 `validation_level=compile_execution`、
`semantic_validation=not_performed`。

标准输出：

```text
/workspace/output/case-results.jsonl
/workspace/output/workload-result.json
/workspace/output/native/case-NNNNNN/yosys.log
/workspace/output/native/case-NNNNNN/netlist.v
/workspace/status/completed.marker
```

综合失败属于 case 评测失败，workload 仍成功写出结果；run plan 非法或输入越界属于
执行错误，进程返回 64。

本地单任务必须通过根目录的 `validate.sh`：

```text
./validate.sh <design.v|design.sv> [--output <directory>] [--top <module>]
```

只传源文件时，脚本校验并综合文件中的全部模块，同时自动创建唯一输出目录并打印其
绝对路径（`Output directory: ...`）。`--top`
仅用于把综合范围限制到指定模块层次；`--output` 用于覆盖自动输出路径。为兼容旧调用，
源文件后的第二个位置参数仍可作为输出目录。脚本每次创建一个禁网、只读根文件系统、
受资源限制的临时容器，并写出 `result.json`、平台标准结果、Yosys 诊断和非空网表；
失败时 `result.json.artifact` 为 `null`，不会引用不存在的网表。
未指定输出目录时，wrapper 日志只写 stdout/stderr，`result.json.log` 为 `null`；显式
指定 `--output` 时才额外保存 `workload.log`。非空输出目录会被拒绝，避免不同任务相互
覆盖。

镜像地址可以在共享配置中保存一次，无需每次 `export`：

```bash
cd software-validation
cp .env.example .env
./yosys/validate.sh ./yosys/examples/counter.v
```

优先级为 `YOSYS_WORKLOAD_IMAGE` 环境变量、共享 `.env`、本地默认镜像。`.env` 仅按
`KEY=未加引号的镜像地址` 解析，不会作为 shell 脚本执行。

## 本地测试与构建

构建上下文必须是仓库根目录：

```bash
cd yosys
uv run --no-project --with-editable '.[dev]' pytest -q

cd ../../..
docker buildx build --platform linux/amd64 --load \
  -f yosys/Dockerfile \
  -t local/yosys-workload:0.67 .
docker run --rm local/yosys-workload:0.67 manifest | jq .
docker run --rm local/yosys-workload:0.67 smoke

./yosys/validate.sh \
  yosys/examples/multiple.v

./yosys/validate.sh \
  yosys/examples/counter.v \
  --output ./yosys-output --top counter

MANIFEST_VERSION=0.67-ci \
  ./yosys/ci.sh local/yosys-workload:0.67
```

端到端运行：

```bash
workspace=$(mktemp -d)
mkdir -p "$workspace/input/dataset" "$workspace/output" "$workspace/status"
cp yosys/examples/run.json "$workspace/input/run.json"
cp yosys/examples/counter.v \
  yosys/examples/counter.sv \
  "$workspace/input/dataset/"
chmod -R a+rwX "$workspace"
docker run --rm --platform linux/amd64 --network none --read-only \
  --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
  -v "$workspace:/workspace" local/yosys-workload:0.67
```
