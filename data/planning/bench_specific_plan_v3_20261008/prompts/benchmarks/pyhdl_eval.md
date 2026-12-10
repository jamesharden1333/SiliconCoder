# BENCH-CODING-PLAN v3 / BENCHMARK pyhdl_eval

固定benchmark.id=pyhdl_eval。依据commit 8454f85774cdbe7ad3123cd57c8104fc2681e4dd，168题、19子类。每次只选一个目标框架和一个主子类，不能把PyMTL/PyRTL/Migen/Amaranth API混写。

## 能力ID / REQUEST.subtask

P01 comb_constant；P02 comb_wiring；P03 comb_gates；P04 comb_boolean；P05 comb_mux；P06 comb_encoding；P07 comb_arithmetic；P08 comb_fsm_logic；P09 comb_parameterized；P10 seq_flipflop；P11 seq_boolean；P12 seq_shift_register；P13 seq_counter；P14 seq_edge_detection；P15 seq_arbitration；P16 seq_fsm；P17 seq_memory；P18 seq_arithmetic；P19 seq_pipeline。

capability_ids必须包含与subtask一致的主ID，允许其他确有证据的关联ID；不能把高级流水任务计作19格全部覆盖。五种DSL各自覆盖这19类，软件之间不能互相充数。

## 框架与材料筛选

direct目标为target_language=Python、artifact_kind=python_hdl_design，target_framework只能pymtl3/pyrtl/myhdl/migen/amaranth；或显式Verilog对照target_language=Verilog、target_framework=verilog、artifact_kind=rtl_design。

实际框架由源码API确认：PyMTL3目录中的PyRTL独立归pyrtl，Amaranth目录中Migen/LiteX归migen并声明附加依赖。普通Python函数、AST优化器、框架安装脚本、测试框架不能当DUT。cross-DSL改写仅在Feature且REQUEST为transfer、契约和转换证据充分时允许；补全/模块不得悄悄把原源码翻译成另一框架。

## 三类任务选择

- code_completion：目标DSL内实际组合/同步更新、Bits/Signal表达式、存储/仲裁/流水控制；保留顶层签名、时钟/复位和使用上下文。short_domain_unit=true，但单常量/孤立直连不适合补全，基础简单任务转由模块题承担而不是强制挖空。
- module_implementation：完整可构建/转换的组件、block、Module或电路构造函数。保留顶层端口和参数；无reset题不得加reset，无定义初始值不得私设。standalone_domain_unit=false。
- feature_implementation：同框架三材料支撑一个有硬件状态/组合语义的功能，如仲裁→有限缓存→背压输出。不得把普通Python队列当电路，也不得要求不可转换的运行时动态行为。P01/P02等简单能力单独不足以构成hard三约束功能，若REQUEST仅要求这些且材料无法形成合规主目标则拒绝。

## 必填输出契约

明确Python文件、目标框架版本、TopModule或真实固定顶层、构造参数、端口类型/位宽/方向、组合/时序域、采样边沿、复位（若有）、期望周期trace和Verilog导出入口。框架版本必须由toolchain或源码兼容证据决定；未知时标needs_setup，不发明新API。参考官方旧版本并不证明当前repo代码能在该版本运行。

无reset流水等题将初始未定义输出与可比较周期分开；不得把X任意当0。参数化题明确合法宽度/深度，不能为了通过转换覆盖原参数。

## 必填验收

导入/语法→框架elaboration/sanity→导出Verilog→指定仿真器周期测试四阶段分别列出，最后一个才是功能证据。测试至少覆盖对应子类的正常与边界：仲裁的多请求/优先级或公平性仅按源码支持；存储的地址/读写延迟；计数的绕回；编码/MUX的优先级；流水的连续不同数据与有效周期。

至少一个“Python能运行/转换成功但硬件结果错”的语义负例，排除仅通过软件计算答案的实现。多框架同源设计需同家族去重，不把框架变体分散到训练/验证造成泄漏。

direct补全format_alignment=context_assisted，符合规格到DSL/Verilog的完整模块/功能native_like；跨框架transfer为adapted_transfer。
