# 各软件的三类任务 prompt 选择

对应配置：`software_prompt_routes.json`。所有路径相对本v3目录；不改变原软件存放路径、旧模板或Debug预设。本文件完成软件级路由设置，未对全部源码自动分配或启动模型。

## 固定对应表

| 数据目录/实际框架 | 选用bench | 补全prompt | 模块实现prompt | 功能实现prompt |
|---|---|---|---|---|
| Synopsys_VCS中的通用RTL | RTLLM-v2，按下表细分 | `assembled/code_completion__rtllm_v2.md` | `assembled/module_implementation__rtllm_v2.md` | `assembled/feature_implementation__rtllm_v2.md` |
| RTL中的基础模块 | RTLLM-v2，按下表细分 | `assembled/code_completion__rtllm_v2.md` | `assembled/module_implementation__rtllm_v2.md` | `assembled/feature_implementation__rtllm_v2.md` |
| PyMTL3实际模型 | PyHDL-Eval / pymtl3 | `assembled/code_completion__pyhdl_eval.md` | `assembled/module_implementation__pyhdl_eval.md` | `assembled/feature_implementation__pyhdl_eval.md` |
| PyMTL3目录中的PyRTL | PyHDL-Eval / pyrtl | 同上 | 同上 | 同上 |
| Amaranth实际模型 | PyHDL-Eval / amaranth | 同上 | 同上 | 同上 |
| Amaranth目录中的Migen/LiteX | PyHDL-Eval / migen | 同上 | 同上 | 同上 |
| MyHDL实际模型 | PyHDL-Eval / myhdl | 同上 | 同上 | 同上 |
| Migen实际模型 | PyHDL-Eval / migen | 同上 | 同上 | 同上 |
| SystemC参考模型 | ChipBench / reference_systemc | `assembled/code_completion__chipbench.md` | `assembled/module_implementation__chipbench.md` | `assembled/feature_implementation__chipbench.md` |
| KLayout_DRC实际规则 | Rule2DRC | `assembled/code_completion__rule2drc.md` | `assembled/module_implementation__rule2drc.md` | `assembled/feature_implementation__rule2drc.md` |
| SPICE_Analog实际网表/处理实现 | NetlistBench | `assembled/code_completion__netlistbench.md` | `assembled/module_implementation__netlistbench.md` | `assembled/feature_implementation__netlistbench.md` |

五DSL可以共用同一套PyHDL-Eval prompt，但REQUEST.benchmark.target_framework必须分别为pymtl3/pyrtl/amaranth/myhdl/migen。它们的capability_ids与19子类覆盖分别统计，不能混池充数。简单常量/连线可以适合模块题，不强迫生成hard功能题。

## RTL/VCS的多bench分配

同一源码的三种题型原则上先固定一个主bench，再选该bench的三个prompt。不是把补全固定给RTLLM、模块固定给ChipBench、功能固定给ArchX；三类都应围绕实际能力。

| 源码支持的主要任务 | 主bench | 三类prompt后缀 |
|---|---|---|
| 基础算术、FIFO/存储、FSM、计数、脉冲/时钟、串并转换 | rtllm_v2 | `__rtllm_v2.md` |
| 复杂/层次算术、迭代数值、FFT/FIR/DCT、卷积、阵列/量化GEMM、AES | archxbench | `__archxbench.md` |
| 明确CPU IP需求、固定提供子模块的集成题 | chipbench | `__chipbench.md` |
| 明确分配为ChipBench自包含RTL任务 | chipbench / rtl_self_contained | `__chipbench.md` |
| 明确分配为五DSL的Verilog对照任务 | pyhdl_eval / 对应19子类 | `__pyhdl_eval.md` |

先尊重明确且与源码相符的目标bench；没有指定时根据更具体的算法/接口证据选择。多个同等具体目标都成立时记录候选并待定，不随机选、不重复生成相同设计充数。default_benchmark只是通过框架/产物检查后的候选，不是所有RTL文件强制属于RTLLM。

## 选择步骤

1. 读取文件实际实现，确认框架、目标产物及源码能力；保留原storage_group。
2. 应用PyRTL/Migen等覆盖规则；排除工具内部、运行包装、无关代码直接占bench配额。
3. 选定benchmark、revision、subtask、capability_ids、target_language、target_framework、artifact_kind、coverage_mode。
4. 对当前请求的task_type选择 `benchmark_prompt_sets[benchmark][task_type]`。
5. 把源码/三材料、依赖与来源组装为v3 REQUEST；由题型模板判断是否成立。不能因为存在路由就跳过证据筛选。

所有软件拥有三类候选prompt，不代表每个文件都适合三类。若只有单个局部算法就不强制Feature；Feature必须三材料、同一目标框架/功能和三个耦合约束。没有匹配能力则unassigned。
