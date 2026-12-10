# BENCH-CODING-PLAN v3 / BENCHMARK rule2drc

固定benchmark.id=rule2drc。代码依据commit 1d011cf79d66c903e1192059e2bf46a355b06b0a，数据分析为2026-10-08所取1000任务快照；REQUEST.revision必须说明实际使用的数据snapshot或固定revision，不能冒称该快照有已核实HF commit。

## 能力筛选表

- D1 primitive_geometry：width/space/separation/enclosure/overlap及方向/完全包含/外伸。
- D2 area_units_boundary：面积、孔洞、尺寸、DBU/µm/µm²与阈值等号。
- D3 selection_exemption：inside/interacting/整形选择、布尔裁剪、豁免与筛选作用域。
- D4 cascaded_derived_layers：多阶段交叠→筛选→膨胀收缩/排除→最终规则。
- D5 geometry_representation：polygon/edge/edge-pair、合并语义与算子输入输出类型。
- D6 hierarchy_connectivity_properties：层次、连接/属性敏感规则及图层映射。
- D7 report_contract：I/O与类别绑定，只作为其他核心能力的附加项；单独运行宏不构成direct规则题。

direct目标target_language=Ruby、target_framework=klayout_drc、artifact_kind=drc_runset。目标是KLayout DRC DSL，不是任意Ruby或Python pya。LVS/PCell/运行包装不按文件夹算DRC。Python几何程序若REQUEST允许transfer且能明确对应规则语义，可做辅助迁移，但不能填Ruby原生覆盖配额。

## 三类任务选择

- code_completion：选择真实规则或派生层链的连续语义区间，保留输入层与输出用途。short_domain_unit=true，可接受短而有类型/几何关系的规则块；不能仅挖报告标题/数值常量。
- module_implementation：完整规则函数或独立runset自然单元，standalone_domain_unit=true。必须保留source/report、图层定义/必要阈值和完整规则I/O脚手架；若这些散布导致无法连续移除主体，选择更内聚单元或拒绝。
- feature_implementation：三材料支持一个多阶段规则功能，例如候选层→条件/豁免→halo→包围/外伸检测。三个耦合约束围绕最终违规集合，不引入与几何无关的并发/回滚；不得机械拼三条互不相关规则。

## 必填输出契约

明确.drc或指定Ruby规则单元；source($input)、report(...,$output)的固定入口；每个输入layer/datatype、单位、阈值与是否包含等号；候选形状域、完整选择/裁剪语义、豁免与派生次序、输出类别精确名称。若题面需层次/属性，给出读取模式与对象类型约束。不能省略“完全重叠也违规”或“外伸也违规”等真实需求后在私有测试新增。

题面表达规则语义，不逐行泄露golden算子序列。保持Rule2DRC Ruby DSL限制；不允许额外requires或外部服务，除非REQUEST明确是另一个transfer任务。

## 必填验收

KLayout成功执行且对每个GDS每个要求类别的标签一致；单纯Ruby语法/存在report不够。至少pass/fail、阈值−1DBU/等于/+1DBU（必须可表示）、空候选层、恰接触/部分交叠/完全包含中本规则适用的场景。级联对每个关键阶段给出能检出漏筛/错序的布局；属性任务包含不同属性集，层次任务包含子cell实例；必须检查漏报与误报。

语义负例保持可执行，例如inside换成interacting、作用域错层、包围方向错误，且明确哪个布局产生标签差异。功能题的新规则需要独立几何构造与预期标签理由；不能只用同一份新生成runset同时产生gold标签。

direct的补全format_alignment=context_assisted，完整规则模块/功能与规格到runset形式一致时native_like；Python迁移为adapted_transfer。
