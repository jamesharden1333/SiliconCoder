# BENCH-CODING-PLAN v3 / TASK code_completion

固定task_type=code_completion。规划一处连续代码补全。原题型成立规则优先：必须有正确、真实、可定位的目标源码与足以推导行为的保留上下文，不将题目变成缺失整个仓库的猜测。

## 边界与难度

1. 优先选8–40行承担目标bench能力的连续核心逻辑，只位于一个完整可见segment，不跨不相关符号，不跨省略区。行数按原文件物理行定位，不能靠注释凑长度。
2. 明确的v3例外：本BENCHMARK允许short_domain_unit时，可选1–7行具有完整领域语义的连续区间；必须包含非平凡行为关系，给出能通过构建却失败的语义负例，并在alignment.task_shape_exception填写原因。单个常量、孤立return、样板不适用该例外。不得超过40行或多处挖空以偷换题型。
3. 空缺可以是组合表达、状态推进、数值处理、几何派生或作用域映射，不以“看起来复杂”替代能力证据。需要整模块重写时拒绝本题型，不自动换题型。
4. 保留输入、类型、局部约定、输出用途、必要依赖与状态契约；若不能从保留上下文和公开规格推导近似唯一的行为答案，重新缩小目标或拒绝。
5. 不要求字节相同答案；golden保存用于重建与验证，等行为合法实现可接受。

## 公开题面

- task_description说明唯一占位区所在的用户可见文件/符号、要恢复的能力和输出，不能逐句暗示golden。
- expected_behavior来自真实源实现，含正常行为及至少一个实际存在的边界/状态场景。
- constraints限定只提交一个连续代码片段、只替换一个占位区；保持外围接口、语义和测试不变，禁止硬编码样例。
- verification至少四项：主要行为、关键分支/状态或结构关系、真实边界、golden通过且语义负例失败。
- completion_strategy为规划私有说明，写“为什么上下文足够与空缺语义闭合”，不写解题过程。
- focus_symbols每项含kind/name/declaration_line，必须是真实可见声明；target_scope用字符串描述唯一连续区域。

## 私有定位

ground_truth字段：source_file、source_sha256、line_start、line_end、blank_replacement、answer_type、verification_oracle。
answer_type固定contiguous_code_completion。blank_replacement是一个适合目标语言/语法位置的单一TODO占位，不泄露答案。行号精确指向源文件；后处理从源文件提取correct_code_excerpt及哈希。本模型不填写计算型哈希或复制答案。

公开答题输出契约固定submission_kind=single_contiguous_snippet；只能指定一个目标文件和一个替换范围。内部模型输出仍是plan JSON，不是让规划者输出待补代码。

短逻辑例外可能被旧v1审阅器的8行门槛拒绝；必须在v3审阅/物化流程中保留该显式标志，不能交旧流程后宣称兼容。
