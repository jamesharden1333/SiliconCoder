# Workload: verilator（Verilog/SystemVerilog 模型输出验证）

`verilator/` 下的固定版本（v5.026）Verilator 验证镜像。默认边界是对模型输出的 Verilog/SystemVerilog 执行 lint 和 C++ 模型编译；仅在显式指定 `--run-tests` 时执行提交的 testbench。也支持受限的 verilator 命令序列。

## Verilator 是什么

| 问题 | 结论 |
|---|---|
| **用途** | 开源最快的 Verilog/SystemVerilog **编译型仿真器** + lint 工具（CHIPS Alliance / Linux Foundation，LGPL-3.0 OR Artistic-2.0）。HDL → 多线程 C++ 模型再编译执行，比解释型仿真器快约 100x |
| **输入** | Verilog/SystemVerilog 源文件（.v/.sv）+ 命令行参数 |
| **输出** | `--cc`：obj_dir/ 下 C++ 模型源码；`--binary`：可执行仿真器 `obj_dir/V<top>`；`--lint-only`：lint 报告；`--trace-fst`：FST 波形 |
| **输出是否需要编译** | **需要（仿真路径）**：核心产物是 C++ 源码，必须 g++/make 编译。`--binary` 自动编译（镜像含 build-essential）；lint 报告不需要编译 |
| **注意** | 不支持 SDF/混合信号；X/Z 处理受限。**Verilator 通过 ≠ 功能完全正确**；功能验证必须由调用方显式提交 testbench |

## 两种模型输出形态

| 形态 | 输入 | 判定 |
|---|---|---|
| **HDL 模式** | 设计代码 .sv/.v（可带 tb_* testbench） | 默认 lint → C++ 模型编译；`--run-tests` 时再执行提交的 testbench。lint/编译失败即 FAIL |
| **命令序列模式** | `commands.txt`（每行一条 verilator 命令） | 安全校验后逐条执行；全部 exit 0 → PASS，任一失败 → FAIL + 命令序号 |

命令序列模式安全设计（模型输出即命令）：命令名白名单（必须 `verilator` 开头）+ shell 元字符黑名单（`; | & $ ( ) < > {}` 引号反斜杠）+ **零 shell 解析**（`str.split()` + 列表传参，不经 shell）+ 单条 `timeout`。

## 使用

### 宿主接口（推荐）

```bash
# 构建（context 为仓库根）
docker build -f verilator/Dockerfile \
  -t local/verilator-workload:5.026 .

# 验证单个设计文件（自动创建唯一输出目录，打印 "Output directory: ..."）
./verilator/validate.sh path/to/design.sv

# 验证模型输出目录（所有 HDL 均编译，不自动运行 TB）
./verilator/validate.sh /path/to/model_output/

# 显式执行目录中的一个 tb_* 或 *_tb testbench
./verilator/validate.sh /path/to/model_output/ --run-tests

# 显式输出目录 + 指定顶层
./verilator/validate.sh design.sv \
  --output ./out --top my_top
```

也可以复制共享配置一次，之后不必在每个 shell 中重复 `export`：

```bash
cd software-validation
cp .env.example .env
./verilator/validate.sh ./verilator/examples/counter.sv
```

优先级为 `VERILATOR_WORKLOAD_IMAGE` 环境变量、共享 `.env`、本地默认镜像。`.env`
不会被当作 shell 脚本执行。

退出码：`0` 成功；`64` 用法错误；`65` 输入类型不支持；`66` 输入缺失/不可读；`73` 输出目录非空；其他非 0 为验证/容器失败。

### 平台契约（容器 entrypoint）

```bash
# 挂载输入：/workspace/input/run.json（计划）+ /workspace/input/dataset/（源文件）
docker run --rm \
  --platform linux/amd64 --network none --read-only \
  --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=64m \
  -e HOME=/tmp \
  -v "$PWD/input:/workspace/input:ro" \
  -v "$PWD/output:/workspace/output:rw" \
  -v "$PWD/status:/workspace/status:rw" \
  local/verilator-workload:5.026

# 其他命令
docker run --rm local/verilator-workload:5.026 manifest   # 打印 image-manifest.json
docker run --rm local/verilator-workload:5.026 smoke      # 内嵌真实处理冒烟（lint+build+sim）
docker run --rm local/verilator-workload:5.026 register --manager-url ... --image-uri ... --digest ... --token ...
```

### 运行计划（run.json）

```json
{
  "schema": "zhiman.eval/verilator-run/1.0",
  "benchmark": "verilator-verification",
  "cases": [
    { "caseId": "counter-hdl", "source": "counter.sv", "tb": "tb_counter.sv" },
    { "caseId": "counter-commands",
      "commands": ["verilator --lint-only --timing counter.sv tb_counter.sv",
                   "verilator --binary --timing --top-module tb_counter counter.sv tb_counter.sv"] }
  ]
}
```

只有计划显式提供 `tb`，或 wrapper 使用 `--run-tests` 时才进入仿真路径。此时顶层取 TB 模块（**Verilator 只仿真 `--top-module` 根的层次**）；默认路径把 testbench 当普通 HDL 一起编译，不把它当作语义 oracle。

## 输出

```
<output>/
├── result.json              # zhiman.eval/software-validation-result/1.0
├── workload.log             # 仅显式 --output 时（默认 stdout 直播，log=null）
├── workload-result.json     # 平台执行摘要（outcome/summary/cases）
└── native/case-000000/
    ├── lint.log             # HDL 模式
    ├── build.log            # HDL 模式（C++ 编译）
    ├── sim.log              # 仅显式运行 testbench 时
    └── cmd-N.log            # 命令序列模式
```

`result.json.workload_result` 固定引用相对路径 `workload-result.json`。成功时
`result.json.artifact` 引用一个非空的工具原生日志；每个日志都包含实际执行的
`verilator` 命令，确保即使工具没有额外输出也存在可读、可审计的主 artifact。

## 本地验收

提交变更前必须在本地调用本目录的 `ci.sh <built-image>`，完成 unit/contract
测试、manifest 校验、smoke、挂载输入、`validate.sh` 全协议验收和并发隔离。
PR/push CI 不会代替这一步，也不要为本 workload 新增自动测试 workflow。

```bash
# 本地完整验收（本机无 docker 时可用 podman shim：PATH 前置 docker->podman 软链）
bash verilator/ci.sh local/verilator-workload:5.026
```

## 目录结构

```text
verilator/
├── Dockerfile              # FROM verilator/verilator:v5.026（pin）+ entrypoint + 内嵌 smoke
├── validate.sh             # 宿主接口（skill 协议：64/65/66/73/--output/result.json）
├── ci.sh                   # 本地验收脚本（唯一参数：已构建镜像）
├── workload.yaml / image-manifest.json / pyproject.toml
├── examples/               # counter.sv + tb_counter.sv + invalid.sv + run.json + commands.txt
├── src/verilator_workload/ # entrypoint( run/manifest/smoke/register ) + runner + register
└── tests/                  # pytest：contract + unit（stub verilator，无需真机）
```
