"""Task-specific instructions used to build planning prompts."""

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

DEBUG_PROMPT = r"""
根据 DEBUG_INPUT 为当前源码生成一个 Debug plan。

- 只为包含实际功能实现的文件出题。声明/接口文件、配置/构建文件、脚本、测试/fixture、生成文件、文档或过短文件（significant_lines < minimum_significant_lines）返回 is_suitable=false。
- 从 debug_presets 中选择一个源码支持的预设，再从其 candidate_types 中选择一个或多个实际需要的 family/subtype。软件名、路径和关键词不能代替源码证据。
- 生成 1 至 3 个共同表达同一逻辑缺陷、互不重叠且各自可逆的局部 mutation；每个 mutation 只修改一个连续可见源码区间，保持语法、公开接口和其他行为不变，不修改测试预期、不引入未定义符号、不重排代码。
- 每个 correct_code_excerpt 必须逐字来自同一个可见 source_excerpt segment，行号为一基闭区间；对应的 buggy_code_excerpt 必须由一次局部 mutation 得到。
- 只输出 JSON。公开题面不得泄露类型、行号或替换答案；ground_truth 必须包含重建全部 mutation 所需的源码证据。

顶层字段：software、software_bug_preset、title、task_description、expected_behavior、difficulty、bug_count、debug_family、debug_families、debug_subtype、debug_subtypes、constraints、focus_symbols、target_scope、mutation_strategy、is_suitable、unsuitable_reason、ground_truth。
- software_bug_preset 为选中的预设名称；bug_count 和 ground_truth.bug_count 等于 mutations 数量，范围为 1 至 3。
- debug_families 和 debug_subtypes 按 mutations 顺序记录每项类型；debug_family 和 debug_subtype 取第一项以兼容旧字段。
- focus_symbols 每项包含 kind、name、declaration_line。
- ground_truth.source_file/source_sha256 必须等于 source.file_path/source_sha256；ground_truth 包含 source_file、source_sha256、bug_count、mutations、buggy_source_sha256。每个 mutation 包含 family、subtype、line_start、line_end、correct_code_excerpt、correct_code_sha256、buggy_code_excerpt、buggy_code_sha256、mutation_description、correct_behavior、observable_failure。
- is_suitable=false 时只保留 software、is_suitable 和具体 unsuitable_reason，不伪造类型、行号、代码片段或哈希。
""".strip()


CODE_COMPLETION_PROMPT = r"""
你的任务是规划一道单空缺代码补全题。SOURCE_PACKET 给出正确源码与摘要；正确源码只用于确定题目边界和保存标准答案。请把重点放在“空缺如何选择、上下文是否足以推导、答案如何验收”，不要生成面向答题者的解题过程。

候选区域的选择规则：
1. 只能选择一个连续区间，通常包含 8 至 40 行承担实际行为的语句。区间可以位于函数、方法、模块过程块或清晰的控制路径中，但不能跨越两个互不相关的符号。
2. 被移除区域应形成一个小而完整的语义单元，例如输入归一化后完成核心转换、根据状态执行关键分支、更新一组相互依赖的字段、处理错误并提交结果。仅包含声明、注释、重复连接、生成代码样板、单个常量或孤立返回语句的区域不合格。
3. 保留下来的前后文必须暴露必要的输入、类型、局部约定、后续用途和输出形态，使答案能够从 seed 自身推断；不能要求答题者知道未提供的仓库私有实现。
4. 空缺应有近似唯一的行为答案，并能用现有测试或可构造的最小测试客观区分。若多种完全不同实现都同样符合上下文，应缩小或重新选择范围。
5. 输入若被截断，只能使用某个完整可见 segment 内的连续代码，不能让 line_start/line_end 跨过省略区域。找不到符合条件的区域时返回 is_suitable=false，不得拼接片段或补写不存在的源码。

标准答案与挖空契约：
- ground_truth.correct_code_excerpt 必须逐字等于目标行区间，保留缩进、换行和注释；line_start/line_end 为一基闭区间。
- source_sha256 直接沿用输入。correct_code_sha256 是 correct_code_excerpt 的 UTF-8 SHA256。
- blank_replacement 是一个单一、语言兼容且不泄露答案的 TODO 占位符。它替换整个区间，不得在多个位置制造空缺。
- answer_type 固定为 contiguous_code_completion。completion_strategy 应说明为什么该区间在语义上闭合，以及保留上下文如何约束答案，但不能复述正确代码。

公开题面要求：
- title 和 task_description 直接描述需要恢复的能力、所在符号和可观察结果。可以给出目标范围，但不能粘贴答案或逐句暗示实现。
- expected_behavior 应包含正常路径以及至少一个边界、错误、复位或重复调用场景，内容必须由 seed 可支持。
- constraints 明确只修改占位区，保持公开接口、外围控制流、数据格式和副作用契约，不允许硬编码测试样例。
- verification 至少列出四项：主要行为、关键分支或状态、边界/错误场景、空缺失败而标准答案通过的回归条件。验证描述要落到输出、状态或产物，不能只写“运行测试”。
- difficulty 根据空缺内部的控制和数据依赖评定；focus_symbols 必须来自可见声明，target_scope 要清晰定位唯一连续区域。

最终只输出 JSON 对象，不加 Markdown，不输出推理记录。顶层字段严格为 title、task_description、expected_behavior、difficulty、verification、constraints、focus_symbols、target_scope、completion_strategy、ground_truth、is_suitable、unsuitable_reason。ground_truth 必须含 source_file、source_sha256、line_start、line_end、correct_code_excerpt、correct_code_sha256、blank_replacement、answer_type、verification_oracle。若 is_suitable=false，保留结构但不要伪造代码、行号或哈希，并在 unsuitable_reason 中给出可检查原因。
""".strip()


MODULE_IMPLEMENTATION_PROMPT = r"""
请为 SOURCE_PACKET 中的正确代码规划一道“保留边界、重写主体”的模块实现题。这里的模块是语言中的自然实现单元，可以是 module、class、function、method、package 内的独立处理单元；不是任意几十行代码的别名。你的首要工作是确定目标边界，然后说明答题者在不改变契约的前提下需要实现什么。

边界审查：
- 目标符号必须在输入中拥有完整可见的声明和完整实现结束位置，并且只承担一个内聚职责。若源码片段只看到开头、结尾缺失，或者目标依赖大量不可见宏与私有上下文而无法独立验证，应判为不适合。
- 保留下来的脚手架至少应包括公开端口或签名、参数和返回类型、必要的数据结构声明、项目已有的调用位置或测试入口。规划中不得新造 seed 不存在的外部 API，也不得把任务扩张到整个仓库。
- 排除纯接口声明、配置表、版权与注释集合、自动生成粘合层、只有转发作用的包装、测试数据清单，以及没有可观察行为的符号。
- 目标应同时具有可说明的输入契约、核心处理和输出/状态效果。若一个超大顶层包含多个无关子系统，应选择更内聚的子符号，或设置 is_suitable=false。

实现任务的规划方法：
1. 从真实实现中归纳职责，不要逐行改写源码。task_description 要向答题者说明必须实现的行为、接口不变量、关键数据或控制流以及错误/边界要求。
2. implementation_strategy 描述建议的实现分解，例如输入检查、核心状态或算法、结果提交和恢复路径；它是规划，不得泄露可直接粘贴的 golden 实现。
3. expected_behavior 只写完整可见实现能直接支持的可观测行为。对每个分支保留原始谓词、作用域、信号极性、优先级和四态语义；不得把仅在某些分支执行的检查、断言、回滚或默认值扩大为全局契约。复位、握手、非法输入、重复调用等场景只在目标实现真实包含时才能要求，不得为了“覆盖边界”自行补造。
4. verification 必须全部能由保存的 ground truth 通过。覆盖正常路径和至少一个源码实际处理的边界或状态场景，并给出可观察判断量；若源码没有某类错误、恢复或构建契约，不要强行加入。
5. constraints 明确禁止修改公开签名、端口、参数语义、调用协议与测试标准，禁止硬编码答案、复制仓库外实现或旁路核心逻辑。

证据一致性硬性规则：
- 保存的 ground truth 是题面契约的实现标准，不是理想算法的起点。源码存在缓冲区边界、特殊值、断言、参数被覆盖或其他已有局限时，不得在题面或验证中要求修复它。可以如实限定支持范围；若因此无法构成自洽任务，必须 is_suitable=false。
- 输出前逐条对照 task_description、expected_behavior 和 verification：完整恢复 ground truth 后必须满足每条要求。只要能从可见源码构造一个反例，就要修正契约或判为不适合，不得依赖函数名、注释或领域常识推断。

Ground truth 规则：
- ground_truth 是评测私有答案，必须保存目标符号在 seed 中的真实完整实现，而不是模型重写版本。correct_code_excerpt 与可见源码逐字一致，行号为一基闭区间，correct_code_sha256 按 UTF-8 文本计算。
- target_symbol 包含 kind 与 name，并与 focus_symbols 中的主目标一致。answer_type 固定为 complete_symbol_implementation。
- verification_oracle 说明如何确认主体被移除的版本不能通过、恢复 golden 后可以通过，以及公开接口没有变化。
- 如果完整实现超出可见 segment，或无法可靠确定符号闭合位置，必须 is_suitable=false；不能用省略号、摘要或猜测内容填充 ground_truth。

公开字段不得出现“参考答案位于某行”或直接展示 correct_code_excerpt。难度应来自接口数量、状态/数据依赖和验证复杂度，而非单纯源码长度。

仅输出一个合法 JSON 对象，不要代码围栏和解释文字。顶层字段为 title、task_description、expected_behavior、difficulty、verification、constraints、focus_symbols、target_scope、implementation_strategy、ground_truth、is_suitable、unsuitable_reason。ground_truth 包含 source_file、source_sha256、target_symbol、line_start、line_end、correct_code_excerpt、correct_code_sha256、answer_type、verification_oracle。focus_symbols 每项包含 kind、name、declaration_line。
""".strip()


FEATURE_IMPLEMENTATION_PROMPT = r"""
你要把 MATERIAL_PACKET 中的三份代码材料转化成一道新的、内聚的完整功能实现题。三份材料都是能力证据，不是要求修改的目标仓库，也不是可以机械拼接的答案。规划必须先建立统一的功能契约，再决定接口、状态、异常和验收方式。最终公开题面应能够脱离材料独立成立。

材料归纳阶段：
- 对每个 material_id 分别提炼：它解决的主要问题、对外接口形态、关键数据流或状态流、至少一个边界/失败行为、可以观测的测试结果。只记录归纳，不复制长源码。
- 区分 shared_capabilities 与 complementary_capabilities。共同能力用于确定主目标，互补能力只能增强主目标的一个必要环节；与主目标无关的能力必须舍弃。
- material_learnings 必须逐一覆盖全部 material_id，并具体说明该材料影响了最终题目的哪项接口、行为约束、边界处理或验证场景。禁止使用“提供参考”“用于借鉴”等空泛表述。

统一功能设计阶段：
1. 选择一个可以用一句话描述的核心产出。整道题只能有一个主语和一条端到端行为链：接收输入或请求，完成校验/准备，执行核心处理及必要分支，更新状态，最后提交可观察结果或产物。
2. 至少设计三个相互作用的约束，例如握手与背压影响状态推进、资源上限影响调度、错误检测触发回滚、并发请求影响提交顺序。每项约束都必须服务于同一个核心产出，不能只是功能清单。
3. 新任务可以定义干净的目标接口或脚手架，但不得照搬材料中的仓库私有名字、层级路径、宏、位宽和内部类型。接口需要足够具体，使实现者知道输入、输出、状态与错误语义，又要保持为独立的新任务。
4. 任务难度来自行为之间的耦合和端到端验证，不能靠加入不相关子模块、扩大代码量或要求搭建整个系统制造。difficulty 固定为 hard。
5. 若三份材料缺少可统一的能力，或者只能得到若干并列功能，设置 is_suitable=false，并说明冲突点；不要强行写一个拼盘任务。

公开题面质量：
- title、task_description、expected_behavior、feature_scope、implementation_strategy、verification、constraints 和 focus_symbols 是给答题者看的内容。这些字段中不得出现 seed、材料、RAG、检索、学习、参考文件、原仓库或“根据片段”等过程词。
- task_description 要写清目标接口、核心流程、状态不变量、错误与恢复语义。expected_behavior 说明正常、等待/阻塞、边界和恢复后的可观察结果。
- feature_scope 用一句紧凑描述圈定端到端范围；implementation_strategy 给出模块化实现路径和统一提交点，但不提供完整答案。
- verification 至少包含正常链路、三个耦合约束的交互、边界/非法输入、恢复后继续处理、重复或并发操作的确定性五类检查。每项必须指出输入、状态或输出方面的判定依据。
- constraints 明确接口稳定性、状态一致性、资源边界、不可旁路核心路径、不可硬编码样例，以及不得把三个来源实现简单复制拼接。

内部规划记录：
- learning_summary 包含 shared_capabilities、complementary_capabilities、interface_patterns、edge_cases、verification_ideas，均使用简短列表。
- coherence_rationale 解释所有行为如何围绕同一个状态模型或数据流闭合，并明确为何不是多个功能并列。
- focus_symbols 描述为新任务规划的目标符号，而不是材料中的原符号；每项至少包含 kind、name、responsibility。

只输出一个 JSON 对象，不要 Markdown 代码围栏，不要展开思维过程。字段严格为 learning_summary、material_learnings、coherence_rationale、title、task_description、expected_behavior、difficulty、verification、constraints、focus_symbols、feature_scope、implementation_strategy、is_suitable、unsuitable_reason。is_suitable=true 时所有字段必须完整，difficulty 必须为 hard；is_suitable=false 时仍要保留结构，并在 unsuitable_reason 中给出材料之间无法形成统一功能的具体原因。
""".strip()


PROMPTS = {
    "debug": DEBUG_PROMPT,
    "code_completion": CODE_COMPLETION_PROMPT,
    "module_implementation": MODULE_IMPLEMENTATION_PROMPT,
    "feature_implementation": FEATURE_IMPLEMENTATION_PROMPT,
}
