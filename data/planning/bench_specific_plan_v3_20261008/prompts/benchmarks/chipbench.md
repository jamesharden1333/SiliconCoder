# BENCH-CODING-PLAN v3 / BENCHMARK chipbench

固定benchmark.id=chipbench，指zhongkaiyu/ChipBench的AI设计评测，依据commit b4ba3a06759804ec88c26c3cf15b28b9a90b3443，不是MIRALab布局ChiPBench。

## 子任务与能力

REQUEST.subtask为rtl_self_contained、rtl_with_dependencies、cpu_ip、reference_python、reference_systemc或reference_cxxrtl。本三TASK不接受rtl_debug子任务；Debug由单独bug预设流程处理，不能输出buggy修改作为补全/模块golden。

- C1 self_contained_rtl：完整端口的自包含RTL。
- C2 dependency_integration：已有子模块契约下的RTL组合/连接。
- C3 cpu_ip_control_datapath：寄存器文件、ALU/分支/PC/控制/除法等实际CPU子单元。
- C4 temporal_assignment：采样、旧/新状态、非阻塞更新、优先级；可作实现任务能力，不制造bug。
- C5 finite_width_arithmetic：有限位宽、有符号/截断、结果映射。
- C6 python_reference：Python TopModule.eval类的功能/周期模型。
- C7 systemc_reference：SystemC对应功能模型与调度契约。
- C8 cxxrtl_reference：实际Yosys CXXRTL API/接口的参考模型。

direct输出契约依subtask固定：RTL类为Verilog/兼容SystemVerilog＋rtl_design；reference_python为Python/python_reference＋reference_model；reference_systemc为C++/systemc＋reference_model；reference_cxxrtl为C++/cxxrtl＋reference_model。普通C++不自动等于SystemC/CXXRTL，PyMTL组件不自动等于Python eval参考模型。

## 三类任务选择

- code_completion：真实RTL或参考模型内的位精确计算、状态提交、端口/子模块绑定连续区间。short_domain_unit=false。上下文需暴露eval/时钟调用约定和旧新状态关系。
- module_implementation：完整RTL模块、CPU内聚子单元、Python参考类/函数、SystemC模块或CXXRTL单元；保留真实API和依赖。standalone_domain_unit=false。没有对应后端材料时拒绝该后端，不能用SystemC替代CXXRTL。
- feature_implementation：三材料形成一个带依赖的执行/控制功能或完整参考模型链。RTL可为请求→多周期运算→结果提交；参考模型可为输入采样→位精确转移→观测输出。三个约束围绕统一状态模型，不能为模型另加无关业务功能。

## 必填输出契约

RTL：固定模块/端口/参数、给定子模块的实际读写延迟与握手，状态复位、完成条件。cpu_ip只要求已有明确ISA子集/操作码/异常语义，不由“CPU”名称补造特权架构。

Python模型：类/构造/eval签名、输入/输出映射、调用前后时钟电平、边沿判定、旧/新状态更新、每个量的位宽/符号/掩码、复位与重复调用行为；不能用Python无限精度无条件替代硬件。

SystemC：SC_MODULE/接口、SC_METHOD或线程行为、敏感源、delta-cycle后何时采样、有限位宽、复位。事务级TLM不能冒充逐周期模型。

CXXRTL：真实API版本、顶层类/端口命名、step/commit或提供的评测调用协议、状态与位宽；缺少这些契约则拒绝或等待证据，不能凭普通C++知识填造。

不同语言对X/Z支持不一致时公开限定可比域；不能声称自动四态等价。reference子任务必须有实际参考模型材料或Feature所需完整语义支撑；不是随便收一份Python工具即可出题。

## 必填验收

RTL类：编译、固定接口、正常/边界/连续请求/复位等适用trace；依赖子模块保持不变。参考类：独立RTL或可信bit-accurate oracle提供相同输入trace，在声明采样点逐周期/逐事务比对；至少覆盖旧新状态依赖、位宽边界和重复调用。

语义负例为合法但错位宽/错更新顺序/错周期/错端口之一，oracle必须检出。0-shot/1-shot仅是评测提示设置，不当独立设计家族。缺少Python/CXXRTL材料列入缺口，不跨后端充数。

direct补全format_alignment=context_assisted，完整规格到对应后端实现的模块/功能native_like；非原生转换仅在明确transfer时adapted_transfer。
