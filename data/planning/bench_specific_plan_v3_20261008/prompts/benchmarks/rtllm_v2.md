# BENCH-CODING-PLAN v3 / BENCHMARK rtllm_v2

固定benchmark.id=rtllm_v2。目标是自然语言规格到功能正确的Verilog设计；默认研究依据为官方v2.0 commit 41b26896e33b536940116a975626455eed3de65e。REQUEST须明确评测revision，v2.1不能静默与v2.0合并。

## 能力筛选表

- R1 integer_arithmetic：加/减/乘/除、比较、累加、BCD、进位/符号/有限位宽。
- R2 fixed_float_numeric：源码实际支持的定点/浮点表示、缩放、舍入与特殊值域。
- R3 control_fsm_counter：FSM、序列检测、计数边界、复位和输出优先级。
- R4 storage_fifo_stack：FIFO/LIFO/RAM/ROM、指针/地址、空满与读写时序。
- R5 pipeline_iteration：数据/valid对齐、迭代完成、吞吐与连续请求。
- R6 clock_pulse_cdc：同步器、边沿/脉冲、分频、跨域控制。
- R7 serialization_width：串并/位宽转换、位序、组帧边界。

只接受真实实现上述能力的RTL主体；VCS/DC脚本、编译器内部代码不属direct。direct：target_language=Verilog或明确可被指定harness接受的SystemVerilog，artifact_kind=rtl_design，target_framework=verilog或systemverilog。框架/语言写法须一致。跨语言DSL/软件参考模型仅可在coverage_mode=transfer且明确转换/对照契约时规划，不算Verilog原生实现配额。

## 三类任务的专属选择

- code_completion：选算术扩展/截断、状态推进、空满比较、valid/data同步、串并组帧中的一个连续语义单元。保留端口与采样时序上下文；不能仅挖一个常量/实例名。short_domain_unit=false。
- module_implementation：优先完整算术、存储、控制或转换模块；输入输出与参数固定，使公开规格足以重建主体。小模块允许easy，不强行引入握手或多周期。standalone_domain_unit=false。
- feature_implementation：三份材料支持同一条硬件链，例如采集→组帧→背压输出，或算术→流水保持→结果提交。至少三约束真实耦合；不因repo复杂就要求整个CPU/SoC。

## 必填输出契约

给出用户文件名、top/module名、每个port的方向/宽度/符号、参数合法域；时钟边沿、复位极性与同步/异步性（若无则明确无）；采样点、固定延迟或完成协议、valid/enable与输出保持条件。对存储明确读延迟和源代码定义的冲突行为；对算术明确结果截断/缩放；对CDC明确时钟域与数字可测范围。不允许输出仅软件计算结果或测试脚本代替RTL。

## 必填验收

至少一个正常trace、一个数值/计数/地址边界、连续不同输入；有复位/背压/空满时增加相应trace。语义负例选错误位宽、错拍或错误边界之一，保持可构建且可检出。指定官方工具链时依版本使用VCS等已知harness；未安装的工具标needs_setup，不声称已通过。多时钟数字仿真不证明亚稳态安全。PPA不是功能oracle，只有REQUEST明确要求且给定库/约束时才另列，不凭空以面积/时序判题。

alignment.format_alignment：补全为context_assisted；完整模块/功能在真实规格→RTL形式一致时为native_like；跨语言为adapted_transfer。
