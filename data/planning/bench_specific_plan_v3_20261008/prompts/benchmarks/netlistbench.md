# BENCH-CODING-PLAN v3 / BENCHMARK netlistbench

固定benchmark.id=netlistbench。依据v2 commit 413c56f4fedd2c574d4be0ffcc66480504f8d364，24 families。它评估SPICE结构识别/编辑，不是Verilog门级综合或模拟数值性能。

## 能力与subtask对应

- N1 device_parameter：T1，器件参数与单位。
- N2 terminal_connectivity：T2a/T2b，语义/有序端子连接。
- N3 node_incidence：T3/T6，节点关联与端子邻接。
- N4 hierarchical_mapping：T4/T5，子电路端口与实例映射。
- N5 atomic_edit：parameter_edit、device_add、device_remove、device_replace、connectivity_edit、rename_propagation。
- N6 flat_sequence：basic_compound_edit_sequence_3step/6step/9step/12step/15step。
- N7 hierarchical_edit：subckt_inline_expand、subckt_port_swap、subckt_internal_compound_3step/6step/9step。
- N8 structural_equivalence：equivalence_judgment_mixed。

REQUEST.subtask指定其中具体family，不以“模拟电路”泛称。无真实SPICE结构/解析/编辑行为则拒绝，不能把ADC Verilog、Pyverilog或幻灯片deck处理映射进来。

## 目标与覆盖模式

原生识别输出严格JSON，等价判断为yes/no，编辑为完整SPICE文本。
- 本三类coding题中，识别/yes-no必须适配为实际可执行的提取/判定函数：target_language为源码语言，artifact_kind=netlist_program，coverage_mode必须transfer，format_alignment=adapted_transfer。直接让答题者填JSON/回答yes不是这三类coding题，拒绝。
- 编辑器函数/程序也是netlist_program、transfer，不假称原生完整SPICE输出分布。
- 确有真实SPICE结构单元且任务要求输出合法SPICE时，target_language=SPICE、target_framework=spice、artifact_kind=spice_netlist可为direct；补全格式仍context_assisted，完整模块/功能仅在原生编辑契约一致时native_like。

## 三类任务选择

- code_completion：解析/规范化、端子绑定、作用域映射或编辑应用的一段语义闭合逻辑；也可在SPICE完整上下文与明确结构契约下选择连续结构片段。short_domain_unit=true，但一条孤立常量、仅改名或无结构可判据的连接不合格。
- module_implementation：完整识别/规范化/编辑函数；可选自然SPICE .subckt实现，standalone_domain_unit=true。subckt题须明确端口、内部结构关系与所需编辑，不能仅凭模拟功能给出结构不唯一的golden后要求IR完全相同。
- feature_implementation：三材料支撑有序平坦/层次编辑功能，约束至少包含对象身份/作用域、后续引用传播、操作先后依赖。识别功能可组合成一个统一查询服务，但不得把多项独立问答硬拼成hard题。

## 必填输出契约

netlist_program：函数/类/CLI确切接口、输入网表/指令格式、返回JSON schema或标签域或完整网表、错误与合法输入域；固定实例/参数/端子的表示。函数返回数据与提交代码是两个层次，必须分开说明。

spice_netlist：明确顶层/子电路范围、端口序、器件集合及受约束节点绑定、允许修改对象、未改对象/指令/注释保留要求、层次命名作用域、数值单位。顶层完整网表结束要求与.subckt的.ends边界分开。输出完整目标产物而不是只列编辑差异。

## 必填验收

对编辑采用规范IR和未改对象不变量；参数按官方支持的数值规范化，R/C/L对称性按oracle处理，MOS/极性源不能任意换端子。识别按字段语义比对，JSON键顺序不当pin order。等价判断同时有等价正例与单一结构差异反例，不能擅自扩大为任意拓扑同构或模拟等价。

长序列必须有先改名后引用、作用域重名、多实例不同实参等针对性用例。不同长度在独立开发集验证；不能仅改一个参数反复复制成15步题。原生benchmark迁移评测必须写进transfer说明，内部函数单测通过不等于原生JSON/yes-no/SPICE任务已通过。
