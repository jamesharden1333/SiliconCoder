# BENCH-CODING-PLAN v3 / OUTPUT

本节定义规划模型输出，不是答题者提交格式。后者写入output_contract及公开题面。

## 顶层与批处理

输入可为单个REQUEST，或REQUESTS数组。固定返回：

{"plan_version":"bench_coding_plan_v3_20261008","results":[...]}

每个输入恰好一条result，顺序一致，不合并不同输入。request_id缺失时该条返回null并拒绝；重复request_id的相关条目全部拒绝。每个result只含request_id、task_type、benchmark_id、plan、alignment。

task_type/benchmark_id固定为本TASK/BENCHMARK值；输入冲突记录在拒绝原因，不随输入改变。

## 拒绝输出

plan只含：
{"is_suitable":false,"unsuitable_reason":"带具体缺项/证据的中文字符串"}

alignment只含：
- screening_decision：rejected。
- rejection_codes：非空数组，从以下选择：invalid_input、task_mismatch、benchmark_mismatch、unsupported_capability、wrong_framework_or_artifact、insufficient_source_evidence、invalid_task_boundary、incoherent_materials、missing_semantic_contract、benchmark_contamination、missing_discriminating_oracle。
- evidence_summary：简短事实字符串；无证据时明确“未提供”，不伪造行号。
- missing_requirements：具体缺少的信息/材料/边界列表，可为空。
- verification_status：not_run。

拒绝时不输出半成品题面、假的golden、建议换成其他题型后的“成功题”。

## 接受输出：plan字段

共同字段：title、task_description、expected_behavior、difficulty、verification、constraints、focus_symbols、is_suitable、unsuitable_reason。
title/task_description/expected_behavior为非空字符串；verification/constraints为非空字符串数组；difficulty为easy/medium/hard；is_suitable=true；unsuitable_reason=null。

code_completion另外仅含：target_scope、completion_strategy、ground_truth。
module_implementation另外仅含：target_scope、implementation_strategy、ground_truth、scaffold_contract。
feature_implementation另外仅含：feature_scope、implementation_strategy、learning_summary、material_learnings、coherence_rationale；difficulty必须hard，不能有ground_truth。

上述附加字段的内部结构按TASK。不增加不属于该题型的字段，不填写correct_code_excerpt或新计算的SHA256。

## 接受输出：alignment字段

所有以下字段必须存在，不增加自由字段：

1. screening_decision：accepted。
2. benchmark_revision：原样复制REQUEST.benchmark.revision。
3. subtask：REQUEST的具体子任务，不能泛化到整个bench。
4. capability_ids：实际覆盖的本BENCHMARK能力ID数组，非空；必须包含REQUEST非空数组里的全部ID。
5. coverage_role：direct或transfer，与REQUEST.coverage_mode相同。
6. format_alignment：native_like / context_assisted / adapted_transfer，按BENCHMARK。
7. transfer_gap：direct时null；transfer时对象{difference, native_evaluation}，二者均具体字符串，说明原生输入/输出差异及最终原生评测方式。
8. evidence：非空对象数组，每项{capability_id, material_id, file_path, source_sha256, line_start, line_end, observed_behavior}。material_id在单源码题为null，功能题必须有真实ID；行号指可见区间。每个能力至少一项证据；功能题三份材料至少各有一项证据。
9. source_roles：对象数组，每份主源码/材料一项{material_id, file_path, actual_framework, artifact_kind, role, evidence_summary}。role使用COMMON定义，不能把工具内核伪报为目标设计。
10. task_shape_exception：默认null；使用short_domain_unit或standalone_domain_unit时为{kind, reason, discriminating_case}。这不豁免来源/验证要求。
11. contract_basis：数组，每项{requirement, basis, evidence_refs}。basis为observed或designed；evidence_refs是evidence数组从0开始的索引。补全/模块行为要求只能observed；功能的新设计可designed并列来源能力索引。完整覆盖关键接口、数据/周期/几何/结构要求，不要求逐字重复全部题面。
12. output_contract：如下结构。
13. oracle：如下结构。
14. dependency_readiness：如下结构。
15. provenance：如下结构。
16. verification_status：not_run。
17. release_gate：blocked_provenance或blocked_execution。

### output_contract（所有键必填）

- submission_kind：single_contiguous_snippet / complete_implementation_unit / bounded_feature_files，严格对应三个TASK。
- target_language、target_framework、artifact_kind：与REQUEST一致且经BENCHMARK校验。
- files：非空数组，每项{path, role, edit_scope}。path是明确的交付相对路径，不含占位符/私有repo路径；role与edit_scope说明文件职责/允许改动。补全仅一个文件。
- entrypoints：非空字符串数组，列出确切顶层/接口/调用形态。
- interfaces：非空数组，每项{name, direction_or_role, type_shape, meaning}，写实际端口或程序I/O字段，不写“接口同原版”。
- legal_domain：非空字符串数组，给出参数/输入/支持范围。
- semantic_rules：非空数组，每项{dimension, rule}。dimension从temporal/numeric/geometry/structure/protocol/state选择，写本题适用的契约。
- not_applicable：数组，每项{dimension, reason}，对明显不适用的时序/复位/并发等解释，不用虚假要求填表。
- output_format：非空字符串，说明答题者输出代码/文件格式及程序运行时输出格式，二者不混淆。
- forbidden_changes：非空字符串数组，与constraints一致。

### oracle（所有键必填）

- method：具体判定方法字符串；不以“LLM审查”为唯一正确性依据。
- stages：非空数组，每项{stage, action, observation, success_condition}。不编造存在的脚本路径；可给出有参数已定义的操作说明。
- test_cases：非空数组，每项{id, inputs, precondition, expected_observation, comparator, covers}；除covers为capability_id数组外，其余为非空字符串。至少正常、边界和区分语义错误的反例。
- negative_controls：至少两个对象，每项{change, remains_buildable, killed_by, expected_failure}；remains_buildable为布尔值，至少一个为true；killed_by是test_cases.id的非空数组。change描述私有验收变异，不能流入公开题面成为答案提示。
- reference_recipe：非空字符串；补全/模块说明从指定源哈希抽取golden再组装运行，功能说明独立oracle如何构建，不假造已存在新golden。
- limitations：字符串数组，如数字仿真不证明亚稳态、仅支持二态等；必须与公开支持域一致。

### dependency_readiness（所有键必填）

- execution_readiness：specified或needs_setup；specified仅表示定义齐全，不代表执行通过。
- toolchain：已知工具/版本对象，未知值为null，不补造。
- provided：实际提供依赖的字符串数组。
- missing_execution_items：尚需安装/定位/构建的工具或文件数组。缺少决定题面语义的类型/系数/接口应拒绝，不能放这里蒙混。
- baseline_evidence：来自REQUEST.execution_evidence的相关记录摘要数组，空则为空。不得改写为本题已验证。

### provenance（所有键必填）

- training_source_status、benchmark_overlap_status：verified或unknown；rejected输入必须拒绝，不会出现在接受对象中。
- design_family：已有明确家族标识或null，不编造已有去重结果。
- notes：字符串数组。未知来源仍可提出候选plan，但release_gate必须blocked_provenance；两状态均verified时release_gate=blocked_execution。

## 输出前机械一致性自查

- 每条输入一条结果；只有指定三TASK，只有当前BENCHMARK。
- 接受对象的plan和alignment同时成立，公共题面完整反映output_contract；source_roles、框架、产物、coverage和format不矛盾。
- 证据索引、source哈希、material_id、行号均可在输入定位，补全/删除主体不跨segment。
- 每个capability_id出现在证据与相关test_case.covers中；所有killed_by引用存在test_case.id。
- 特殊边界标志仅用于BENCHMARK明示允许的场景；Feature始终hard且三材料、三耦合约束。
- 不输出计算型哈希、大段golden、未执行的测试成功声明。最后仅输出JSON。
