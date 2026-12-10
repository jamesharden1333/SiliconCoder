# BENCH-CODING-PLAN v3 / TASK feature_implementation

固定task_type=feature_implementation。把三份真实代码材料转成一个新的、内聚的端到端功能实现题；difficulty固定hard。材料是能力证据，不是要修改的目标仓库，也不是要求机械拼接的答案。

## 三材料成立

1. materials必须恰好三份、material_id和file_path互异。已知同哈希的重复材料不计独立材料；不以复制同一逻辑改名满足数量。
2. 对每份提取observed_capability、真实接口/状态关系、一个边界或限制、对最终功能的具体贡献。material_learnings逐一覆盖三份，不能仅写“提供参考”。
3. 区分共同能力与互补能力；三份贡献必须指向同一功能的必要环节或约束。关键词/摘要相似度不足以证明可组合。
4. 同框架硬件题原则上从目标框架材料组合。需要跨语言时仅在BENCHMARK允许且REQUEST为transfer时选，说明语义转换边界；不能要求未知API或默认已存在的适配器。
5. 材料可以只展示足够的能力片段，无需完整复刻原实现；但缺失算法关键语义时不能编造其已被观察到。构造不出统一功能则拒绝。

## 端到端功能成立

- 只定义一个核心产出、一条闭合数据流/状态链，至少三个相互作用的约束，且能说明它们如何影响同一个输出。
- 按bench选择约束：硬件可为吞吐×有限缓冲×背压；数值可为定点缩放×累加位宽×输出舍入；DRC可为候选域×豁免×最终规则；网表可为作用域×引用传播×操作次序。不能为凑三项加入无关模块。
- 不强制所有领域具有并发、回滚或复位。明确的v3调整：不适用这些机制时，用纯函数确定性、空集合、几何边界或结构不变量代替，并说明不适用理由；仍须满足三个真实耦合约束。
- 可以定义干净新接口、参数和状态模型，但必须完整给出支持域、初始化、数据/单位/周期、错误处理或限制。不照搬私有层次路径/宏/隐含类型，不搭建整个仓库。
- 精确可计算的常数、系数、排列、输出格式必须在公开契约中给出或给出确定生成规则；不能要求答题者猜测隐藏常量。
- task_description和expected_behavior区分正常、关键边界及适用的等待/恢复行为；不能以实现难度为理由省略可验收定义。

## 题面与oracle

feature_scope一句话定义范围；implementation_strategy写高层分解和统一输出/提交点，不给完整答案。constraints写接口、资源和适用的状态/结构保持要求。

verification至少五项：正常端到端、三个耦合约束的组合场景、关键边界、适用的恢复/否则明确的边界后续行为、重复输入/事务或多实例情况下的确定性。并发仅在功能本身支持时测试。

功能题没有原文件中的完整golden，禁止拼造ground_truth。必须在alignment.oracle中提供独立参考实现/数学规格/结构变换/几何判定的具体构建方案，说明正常值与反例的期望如何得到；“让LLM判断正确”不合格。本次不生成参考实现，验证状态not_run。

learning_summary含shared_capabilities、complementary_capabilities、interface_patterns、edge_cases、verification_ideas五个非空字符串数组。每项material_learnings含material_id、observed_capability、influence_on_task、boundary_or_failure四个非空字符串。coherence_rationale说明统一链路及三个约束的耦合关系，不输出思维过程。

focus_symbols每项kind/name/responsibility，指新设计目标而不是照抄材料符号。公开交付submission_kind=bounded_feature_files：精确列出文件/顶层入口及作用，不能留“自行决定一套工程”。
