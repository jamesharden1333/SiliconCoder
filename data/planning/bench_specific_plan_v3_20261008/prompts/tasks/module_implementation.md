# BENCH-CODING-PLAN v3 / TASK module_implementation

固定task_type=module_implementation。规划“保留边界，重写主体”的完整内聚实现单元。模块可以是HDL module、class、function、method或语言中的完整自然单元，不是任意行块。

## 边界成立

1. 声明、完整实现结束和必要上下文必须可见。target_symbol必须来自真实源码，不根据摘要新造。截断不自动拒绝，但目标不能跨缺失区域。
2. 保留端口/签名、参数、必要类型/常量/依赖声明和结束分隔符。只能删除一个连续主体范围，既不能误删用户必须知道的私有类型，也不能把多个无关模块并为一道题。
3. Python完整golden范围含装饰器，删除主体时保留装饰器和def/class签名；C/C++包含多行返回类型和模板声明；HDL保留端口和endmodule等闭合结构。
4. 明确的v3例外：BENCHMARK允许standalone_domain_unit时，可选择完整、可执行且内聚的DRC runset或SPICE subckt自然单元。必须定位完整边界与固定I/O，把规则主体/内部结构限制为一个连续可替换区，保留必要输入/报告/参数/端口脚手架。不能把整个包含无关规则的PDK deck当一个模块。填写alignment.task_shape_exception。
5. 排除只声明、转发、无可观察目标行为的单元；bench中的简单原语可做easy完整实现题，但不能用它填高级算法覆盖。

## 行为成立

- 题面契约必须全部能由保存的源golden通过。按真实谓词、信号极性、优先级、四态/初始行为、参数域解释，不自动扩成理想算法或健壮性要求。
- 模块承担一个明确职责：输入→核心处理/状态→可观察输出。目标bench能力必须处于核心行为，而不是只在导入/注释中提到。
- task_description向答题者给出完整公开接口、合法输入、时序/数值/几何/作用域中适用的契约，不要求查看原repo。
- implementation_strategy仅给高层职责分解，不提供golden算法逐句答案。
- verification覆盖正常行为、源实现实际支持的边界、状态/结构不变量及接口兼容；至少一个语义负例不能通过。

## 私有定位

ground_truth字段：source_file、source_sha256、target_symbol（kind/name）、line_start、line_end、answer_type、verification_oracle。answer_type固定complete_symbol_implementation。源码字节和计算型哈希由后处理器提取，不由模型计算。

scaffold_contract字段：remove_body_line_start、remove_body_line_end、preserve。范围位于完整实现区间内部；preserve明确列出保留签名/端口/类型/结束分隔符/必要声明，不用“保留接口”四字代替。

focus_symbols含kind/name/declaration_line；target_scope为字符串。公开答题输出契约固定submission_kind=complete_implementation_unit，明确交付完整符号还是完整runset文件，提供方负责按照scaffold_contract组装，不能让答题者猜答案应含哪些边界。

保存golden不代表已经运行。若原golden与任务要求矛盾，修正要求至源行为且仍满足REQUEST，或拒绝；不能将其转成Debug题。
