# Benchmark-specific task prompts

## 推荐用法

直接选择 `assembled/<task_type>__<benchmark>.md` 作为规划指令，下一条输入消息提供符合COMMON定义的REQUEST JSON。批量输入可用REQUESTS数组，每条请求独立返回结果。

例如：

- `assembled/code_completion__pyhdl_eval.md`：指定DSL的能力定向补全。
- `assembled/module_implementation__rule2drc.md`：完整DRC规则实现。
- `assembled/feature_implementation__archxbench.md`：复杂算法/加速器功能实现。

三种task_type：`code_completion`、`module_implementation`、`feature_implementation`。
六个benchmark：`rtllm_v2`、`archxbench`、`netlistbench`、`rule2drc`、`pyhdl_eval`、`chipbench`。

| Bench | 补全 | 模块实现 | 功能实现 |
|---|---|---|---|
| RTLLM-v2 | [完整prompt](assembled/code_completion__rtllm_v2.md) | [完整prompt](assembled/module_implementation__rtllm_v2.md) | [完整prompt](assembled/feature_implementation__rtllm_v2.md) |
| ArchXBench | [完整prompt](assembled/code_completion__archxbench.md) | [完整prompt](assembled/module_implementation__archxbench.md) | [完整prompt](assembled/feature_implementation__archxbench.md) |
| NetlistBench | [完整prompt](assembled/code_completion__netlistbench.md) | [完整prompt](assembled/module_implementation__netlistbench.md) | [完整prompt](assembled/feature_implementation__netlistbench.md) |
| Rule2DRC | [完整prompt](assembled/code_completion__rule2drc.md) | [完整prompt](assembled/module_implementation__rule2drc.md) | [完整prompt](assembled/feature_implementation__rule2drc.md) |
| PyHDL-Eval | [完整prompt](assembled/code_completion__pyhdl_eval.md) | [完整prompt](assembled/module_implementation__pyhdl_eval.md) | [完整prompt](assembled/feature_implementation__pyhdl_eval.md) |
| ChipBench | [完整prompt](assembled/code_completion__chipbench.md) | [完整prompt](assembled/module_implementation__chipbench.md) | [完整prompt](assembled/feature_implementation__chipbench.md) |

`examples/module_rtllm_request.json`提供一个完整、有精确源码哈希/行号的请求示例；源码是专为接口说明编写的简单Verilog fixture，不是从用户语料筛选出的训练题，也不是已执行的评测结果。替换REQUEST的任务/bench时必须选对应assembled文件。

## 文件职责

| 文件 | 作用 |
|---|---|
| prompts/00_common.md | 实际框架/产物筛选、证据、bench能力、公开契约、验收与来源规则 |
| prompts/tasks/code_completion.md | 单个连续语义区间、上下文充分、精确定位、限定短领域逻辑例外 |
| prompts/tasks/module_implementation.md | 完整内聚单元、真实接口/行为、主体删除与脚手架契约 |
| prompts/tasks/feature_implementation.md | 三份材料、一个端到端功能、三个耦合约束、独立oracle方案 |
| prompts/benchmarks/*.md | 六bench的能力ID、目标交付物、三种题型选择、专属验收 |
| prompts/90_output_contract.md | 固定JSON输出：plan与alignment分开，接受/拒绝结构与逐项类型 |
| assembled/*.md | 18份完整prompt，使用时无需手工拼接 |
| manifest.json | 版本、组合顺序、支持范围与兼容边界 |
| assemble_prompts.sh | 确定性重建18份组合prompt；只拼接文字，不批量套模板造题 |

若修改分层模板，运行 `bash assemble_prompts.sh` 重建18份文件。脚本只需要bash/jq，不调用模型、不改生产源码。

## 公共规则与专属规则怎样分工

原有质量规则继续负责题型成立：补全连续且可推导；模块完整且golden满足题面；Feature三材料支撑一个连贯hard功能。新增bench层负责：

1. 当前源码究竟实现哪项目标能力，而非仅属于相关repo。
2. 交付物是否为bench需要的RTL、指定DSL模型、Ruby DRC、SPICE产物或参考模型。
3. 周期/数值/几何/结构输出契约是否完整，测试能否区分语义错误。
4. 是direct能力覆盖，还是需要原生评测确认收益的transfer；补全额外上下文通过format_alignment单列。
