# OpenROAD Flow Scripts workload

OpenROAD Flow Scripts（ORFS）26Q2 的固定版本 `linux/amd64` workload，用于把一个
RTL 设计完整执行到 GDSII：Yosys 综合、floorplan、placement、CTS、routing 和
finishing。首版固定使用开源 Nangate45 平台。

## 固定来源

- 上游：<https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts>
- ORFS tag：`26Q2`
- source commit：`036d106273e66855cd5214d49518fd0f0df7de61`
- 基础镜像：`openroad/orfs@sha256:7832ae885e62933fcbfc486fbd9133f8c3bd1206d15c96e93bfad97432947b61`
- ORFS build/run scripts：BSD-3-Clause；镜像中的 OpenROAD、Yosys、KLayout、平台和
  设计资产各自保留其上游许可证，详见镜像内 `/OpenROAD-flow-scripts`。

这里复用官方、固定 digest 的二进制镜像，而不是再次源码编译；该镜像已包含互相匹配
的 ORFS 脚本、OpenROAD、Yosys、KLayout 和 Nangate45 平台数据。workload 层只增加
受控输入协议、结构化结果与验证入口。

官方建议最小 1 CPU/8GB，推荐 4 CPU/16GB。wrapper 给每个容器设置 4 CPU、8GB、
512 PIDs、1GB `/tmp` 和 30 分钟默认 flow timeout。资源较小的执行器可以设置
`OPENROAD_FLOW_CPUS=1..4`；Docker CPU 限制和 ORFS `NUM_CORES` 会保持一致。

## 输入目录

调用只需要传设计目录：

```text
my-design/
├── design.json
├── design.v
└── constraint.sdc
```

`design.json`：

```json
{
  "schema": "zhiman.eval/openroad-design/1.0",
  "design_name": "counter",
  "platform": "nangate45",
  "verilog_files": ["design.v"],
  "sdc_file": "constraint.sdc",
  "die_area": [0, 0, 100, 100],
  "core_area": [10, 10, 90, 90]
}
```

文件路径必须是设计目录内的安全相对路径。首版只允许 `nangate45`，避免用户输入任意
Make/Tcl 配置。面积字段可省略并使用示例默认值；较大设计应显式提供合理的 die/core
边界。可以在不改变调用协议的情况下继续增加审核过的平台。

## 使用

```bash
cd software-validation

# 本地镜像默认名为 local/openroad-flow-workload:26Q2
./openroad-flow/validate.sh ./openroad-flow/examples/counter

# 显式输出目录才保存 wrapper 层 workload.log
./openroad-flow/validate.sh ./openroad-flow/examples/counter \
  --output ./openroad-output
```

也可以在共享 `.env` 中配置发布镜像：

```dotenv
OPENROAD_FLOW_WORKLOAD_IMAGE=local/openroad-flow-workload:26Q2
```

优先级为 `OPENROAD_FLOW_WORKLOAD_IMAGE`、共享 `.env`、本地默认镜像。

成功结果包含：

```text
<output>/
├── result.json
├── workload-result.json
├── case-results.jsonl
└── native/case-000000/
    ├── openroad-flow.log
    ├── logs/
    ├── reports/
    └── results/nangate45/<design>/base/6_final.gds
```

默认输出目录只向 stdout/stderr 直播 wrapper 输出，`result.json.log=null`；显式
`--output` 时额外写 `workload.log`。`6_final.gds` 必须非空，并在本地验收中由 KLayout
重新读取。flow 成功和 GDS 可读取证明工具链执行完整，不等价于 RTL 功能正确；功能
正确性仍需要 testbench 仿真或形式等价验证。

## 构建与验收

```bash
cd <repository-root>
docker buildx build --platform linux/amd64 --load \
  -f openroad-flow/Dockerfile \
  -t local/openroad-flow-workload:26Q2 .

docker run --rm --platform linux/amd64 \
  local/openroad-flow-workload:26Q2 manifest | jq .
docker run --rm --platform linux/amd64 \
  local/openroad-flow-workload:26Q2 smoke

openroad-flow/ci.sh \
  local/openroad-flow-workload:26Q2
```

提交变更前必须在兼容的本地原生 `linux/amd64` 环境（例如 h200）执行 `ci.sh` 的
完整 RTL→GDS 验收。`SOFTWARE_VALIDATION_CI_PROFILE=hosted-smoke` 只覆盖单元测试、
manifest、synthesis smoke 和 CLI 契约，不能替代完整本地验收。

GitHub Actions 不构建、测试或发布该镜像，因为 GitHub 没有 Harbor 凭据。获得发布
授权后，在本地登录 Harbor，推送通过完整验收的同一镜像，再验证远端 digest。
