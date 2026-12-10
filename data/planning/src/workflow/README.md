# 通用 Plan 工作流

入口为 `src/workflow/run.py`。工作流只负责源码到 Plan 的通用编排，不内置具体项目的名称、路径、背景或 Bug 预设。这些信息由外部输入配置提供，领域上下文解析由公共上下文模块负责。

## 模型执行后端

当前默认 `model_backend: "codex"`，前置筛选复核、分类、分类合并、路由及 Plan 生成
均通过已有 `codex exec` 执行器运行。`codex` 字段指定可执行文件；模型、推理强度及认证
继承本机 Codex CLI 配置。任务使用 ephemeral、read-only 模式，保存最终 JSON 与事件日志。

```json
{
  "model_backend": "codex",
  "codex": "codex",
  "model_api": null
}
```

需要直接 Responses API 时，显式设置 `model_backend: "openai_api"` 和 `model_api`
（model、reasoning_effort、base_url、api_key_env）；此模式仍保留兼容。
切换执行方式后使用新的 `run_root`，不复用旧后端的失败记录或混合运行产物。

摘要阶段使用 `summary_config` 或 `SUMMARY_MODEL` 指定的模型。已有摘要时，可设置 `software.summary_cache` 并启用 `existing_summaries_only`。

官方非交互执行说明：https://developers.openai.com/codex/noninteractive

## 摘要校验与候选索引的职责

`summaries` 校验合格输入的内容唯一性、输出路径和数量覆盖、摘要非空，以及每条摘要的 `source_sha256` 与合格源码快照记录一致；复用缓存时还检查摘要模型。哈希一致只证明源码版本匹配，不代表模型摘要语义已审核。该阶段复用已读取的 eligible 清单，不重复读取。

当前流程的 `inventory` 直接关联已校验摘要与源码元数据，不再对同一批内容哈希执行第二次唯一性检查，也不重建前置去重映射。全量依赖路径、稳定 seed ID 和重复数量统计仍保留。只有缺少前置去重产物的旧检查点，才执行历史兼容去重。恢复运行时的产物哈希检查仍由工作流引擎负责。

## 执行流程

```text
preflight → source_filter → filter_review → summaries
→ taxonomy → inventory → routing（可选题型均衡）
→ planning → export → usage_report → finalize
```

| 阶段 | 工作 | 主要产物 |
|---|---|---|
| preflight | 检查输入、模型执行器和配置，记录程序哈希 | preflight.json、输入上下文快照 |
| source_filter | 扫描源码、校验读取与路径，保存源码快照，机械筛选与内容去重 | mechanical_filter_inventory.jsonl、源码快照 |
| filter_review | 复核待定源码是否适合成为候选；去重后保留合格项 | eligible.jsonl、filter_inventory.jsonl、duplicate_sources.jsonl |
| summaries | 校验已有摘要的路径、源码哈希和模型并复用；按配置决定是否允许补生成 | summaries.jsonl |
| taxonomy | 从摘要归纳并合并功能分类，不按语言或仓库划分类别 | taxonomy.json、taxonomy_proposals.json |
| inventory | 关联已校验摘要，生成稳定 seed ID、候选列表和完整依赖索引；复用上游去重映射 | candidates.jsonl、inventory.jsonl |
| routing | 判断适用性、认可题型与首选题型；按配置进行数量均衡 | routing.initial.jsonl、路由报告 |
| planning | 组织源码与依赖证据，生成四类 Plan，检查源码定位与题型约束 | planning/accepted.jsonl、rejected.jsonl、progress.json |
| export | 保存接收的 Plan 和文件清单 | delivery/attempt-NNN/plans.jsonl、manifest.json |
| usage_report | 汇总本轮模型调用用量，区分外部缓存 | usage_report.json |
| finalize | 汇总数量、候选处理状态与拒绝记录 | final_report.json |

四类任务为 Debug、单空缺代码补全、模块实现、功能实现。功能实现使用一个 seed 和两份补充材料。每个候选在一轮中只选择一种题型。

## 功能分类的递归合并

摘要按原有顺序、每批 `taxonomy_batch_size` 条（默认 100 条）归纳分类建议。
第一层仍按最多 10 批结果一组进行模型合并；从第二层开始，每次最多合并 2 批，
后续各层及最终合并都遵守两批上限，直到只剩最终分类。每层按原有顺序相邻分组，
非最终层仅剩一个批次的组直接传递到下一层，不为该单批额外调用模型。
例如 93 或 94 个原始批次：第一层得到 10 组，随后按 10 → 5 → 3 → 2 → 1 逐层合并；
62 个原始批次则是 7 → 4 → 2 → 1，不再将第一层的全部结果一次性汇总。
这些上限指每次输入的批次数，不是类别数或 token 数。

每组合并采用两步流程（merge_strategy=catalog_assignment_v2）：

1. **归纳类别目录**：模型只生成 cluster_name、scope，类别 ID 由程序生成。
   此步不要求模型一次列出全部 proposal_indices；仍需从所有给定候选类别归纳功能边界。
2. **分批分配类别**：每次最多 50 个输入候选类别，并提供完整的已归纳类别目录。
   模型对每个输入只返回其原序号字符串（file_path 字段）和一个 cluster_id。
   程序维护输入清单、校验分配，并反向构建每个类别的 proposal_indices。
   没有输入被分配到的空类别不进入合并结果。

分配记录逐项校验：漏项、重复项（即使两条内容相同）和非法类别 ID 均为无效分配；
重复项不擅自取第一条。合法且唯一的其他分配保留并持久化，后续请求只包含未解决输入。
错误反馈逐项给出具体序号和原因；已确认项不会因其他项重试而重新分配。
请求范围外的记录不进入结果，保留在原始响应及诊断中。
每个分配批次共用最多三次失败预算，格式、传输、超时和记录校验失败均计入，
缩小重试范围不重置预算；用户主动中断不计入。恢复运行继续复用已确认分配和剩余预算。

类别目录任务累计三次失败后，丢弃无效生成，按原输入的完全相同类别名归并。
分配批次累计三次失败后，只丢弃仍未解决的模型分配，保留这些输入的原类别名称和边界，
并记录 fallback；已通过校验的其他分配保留，继续处理后续批次及合并层级。
回退不是模型分配成功，也不会静默丢失原输入。最终及每层均校验每个输入恰好覆盖一次，
将局部序号展开回原始分类建议；最终 proposal_indices 始终对应 taxonomy_proposals.json。
这保证结构及索引覆盖，不代表语义分类质量已经独立验证。

第一层及上层的分组顺序、10/2 批上限保持不变。相同输入的旧版成功合并缓存仍可复用，
但必须重新通过提示词哈希、字段及完整索引覆盖校验；不会再发起旧版整表索引合并请求。
新增目录、分配任务分别使用 -catalog-v2、-assign-v2-batch-NNNN 键与实际提示词哈希，
避免与旧版请求混用；目录或输入变化会产生新缓存身份。
原始响应不修补，语法错误不会通过补括号后被当作成功结果。

taxonomy_report.json 的 merge_batch_limits 记录 first_level=10、later_levels=2，
assignment_batch_size 记录 50；merge_calls 记录每组使用新版流程或旧版已校验缓存、
各分配批次的输入/成功分配/回退数量。taxonomy.discarded.jsonl 保留耗尽预算的诊断及未解决序号。
运行中的 Python 工作流不会热加载修改；需在下一次启动或恢复运行时使用新版逻辑。

## 配置与运行

共用参数位于 `configs/workflow.defaults.json`。新运行配置可使用：

```json
{
  "extends": "/absolute/path/to/configs/workflow.defaults.json",
  "context_profile": "/absolute/path/to/input-context.json",
  "run_root": "/absolute/path/to/new-run",
  "existing_summaries_only": true,
  "selection_mode": "available",
  "balance_routing": true,
  "workers": {"model": 16}
}
```

外部 `context_profile` 提供 `name`、`source_root`、`summary_cache`，可选 `prefilter_artifacts`、`background` 和 `debug_presets`。新领域可显式提供背景和预设，不要求修改工作流代码。也兼容将这些输入放在运行配置的 `software` 对象中。领域背景只用于理解源码，不替代源码证据。

`extends` 和 `context_profile` 的相对路径以当前配置文件所在目录解析；源码、缓存和运行目录的相对路径以项目根目录解析。使用独立 `run_root` 隔离实验。

```bash
python3 src/workflow/run.py --config /absolute/path/to/run.json --plan
python3 src/workflow/run.py --config /absolute/path/to/run.json
python3 src/workflow/run.py --config /absolute/path/to/run.json --status
python3 src/workflow/run.py --config /absolute/path/to/run.json --until routing
```

`--plan` 只预览配置和阶段，不创建运行目录或调用模型。`--until routing` 可先完成分类、路由与均衡，再用相同配置继续生成。

`existing_summaries_only: true` 限定候选来自已有摘要，不新增摘要；未列入摘要的源码只保留为依赖证据。
已有摘要的 `source_sha256` 与源码快照不一致时，`source_filter` 默认丢弃该候选，
标记为 `summary_source_hash_mismatch`，继续处理其余候选，不改写原摘要或伪造哈希。
丢弃项不进入模型复核、摘要复用、分类、路由或 Plan 生成；经完整性校验的源码快照仍可作为依赖证据。
运行目录的 `discarded_summary_cases.jsonl` 记录文件路径、丢弃原因、摘要哈希、快照哈希及缓存路径，
`mechanical_filter_report.json` 和阶段状态记录丢弃数量，台账纳入断点恢复的产物哈希校验。
没有不一致项时也生成空台账。若排除后无合格候选，流程仍明确报告没有可用输入，不宣称生成成功。
摘要路径缺失、冲突记录、模型不匹配及源码快照损坏仍按原有完整性检查报错。

`filter_review` 是生成前的源码候选筛选。`defer_filtered_review: true` 可暂存待复核项，只处理机械筛选已通过的候选。

## 题型均衡

默认 `selection_mode: "available"`，不设固定题数，处理全部可用候选。开启 `balance_routing: true` 后，在模型完成路由与规划开始之间执行确定性分配：

1. 只在每条记录的 `suitable_task_types` 中选择；缺少该列表时只使用原首选。
2. 优先处理可选题型少的样本，同等条件按样本评分降序。
3. 选择当前分配数量较少的题型；平局时优先模型原首选，再按固定题型顺序选择。
4. 保留每份源码只分配一种题型的约束。

保存 `routing.initial.jsonl`、`routing.balanced.jsonl` 和 `routing_balance_report.json`，记录前后数量、认可容量、改派数量与排除原因。三份产物纳入断点完整性检查。均衡不保证容量有限的题型或最终接收数量完全相等。

可选 `selection_mode: "quota"`，需显式提供四题型正整数 `targets`；按认可题型平衡配额。未达到目标时报告缺口，不降低源码和题型约束。

## 源码与任务约束

保留以下确定性检查：输入路径范围、源码快照和 SHA256、摘要覆盖和哈希、依赖证据、可见源码窗口、标准答案片段与行号、Debug 变异范围、补全单空缺与长度、模块符号边界及接口保留范围。违反约束的计划记录拒绝原因。

导出内容是 Plan JSONL，包含题面与任务规划所需的答案信息。该文件应作为规划产物使用。

## 状态与恢复

所有模型任务默认采用统一的 **累计三次失败后丢弃** 策略，无需配置开关：包括摘要 API、
前置筛选、分类、递归分类合并、路由、Plan 生成与字段/任务约束校验、独立审查。
JSON 解析、缺失/重复/错误路径、字段错误、超时、连接失败、API HTTP 错误和调用进程异常退出共用一个计数；
不同错误交替出现也不会重置计数。总共最多三次失败，不是初次调用后再重试三次。
旧配置的 invalid_generation_limit、环境变量 WORKFLOW_INVALID_GENERATION_LIMIT 和 CLI retries
不再放宽或关闭这个上限；保留旧配置内容是为了兼容原运行目录的配置指纹。

首次使用原任务提示词；第二、三次使用原任务加上最近一次具体错误反馈，要求完整重新生成。
反馈包含 JSON 错误行列与位置、有限长度的错误上下文/尾部和未闭合容器；路径覆盖错误列出
missing_paths、unexpected_paths、duplicate_paths。传输错误反馈包含类型和原因，不假装成 JSON 错误。
摘要反馈要求完整的一句功能摘要，其余 JSON 任务要求完整 JSON；不自动补括号或接受修复后的输出。

原任务哈希在 policy.json 中固定，用于合并同一任务的失败次数。每次实际请求仍按完整提示词
计算 prompt_sha256；反馈变化时实际哈希也变化，相同错误反馈可能产生相同实际哈希。
因此应检查实际 prompt.txt 和 policy.json，不能仅凭原任务哈希判断是否带反馈。
原始响应、每次错误和任务台账均保留。恢复时识别旧的同提示词失败记录以及旧 schema/feedback
重试记录，已经累计三次失败的任务不会发起第四次调用；用户中断或主动停止不计作生成失败。

丢弃粒度与记录位置：

- 摘要：跳过对应文件的摘要任务，写入 summaries.discarded.jsonl 和 summary_generation/invalid_generations/；其余成功摘要继续分类，源码保留在依赖清单。
- 前置筛选：该候选不进入摘要，记录筛选拒绝原因与 semantic/invalid_generations/ 台账。
- 分类：丢弃失败的类别建议，保留原摘要；合并失败时保留已校验建议并按完全相同名称归并，taxonomy_report.json 显式记录回退。
- 路由：保留已通过独立记录校验的结果，对剩余失败候选写入终态拒绝，继续后续候选。
- Plan 生成或独立审查：失败批次的候选写入 rejected.jsonl，状态 invalid_generation_discarded，附原因和 planning/invalid_generations/ 台账路径；调度器继续后续批次。

只有通过相应校验的内容才可交付。路由允许持久化部分成功结果，恢复时重新检查；其他缓存同样
重新校验。丢弃的是失败任务，不删除源码和原始日志，也不把失败或配额不足标成成功。
源码/配置/检查点损坏等本地完整性错误仍明确报错；跨实验队列会记录该实验状态并继续后续实验。

同一运行目录使用文件锁，防止重复启动。状态保存在 `workflow_status.json`；各阶段日志位于 `logs/`。完成阶段恢复前检查产物哈希、源码快照和交付文件清单。仅提高 `model_timeout` 可在原运行目录恢复，程序核对原配置哈希并在状态中记录超时变更；其他配置变化仍需新运行目录。新超时由重新启动的进程加载，不会热更新已有请求。

模型请求按完整 Prompt 哈希复用已完成响应。失败、中断或结构不完整的响应不能计为完成。格式重试仅用于获得合法记录。


available 模式以全部候选得到接收或拒绝结论为完成条件；quota 模式以达到指定数量为完成条件。退出码 0 表示完成或到达指定阶段，3 表示数量或候选处理未完成，其他非零表示失败。应结合顶层状态判断结果。

## 运行时并发调整

路由和 Plan 调度器默认读取本运行目录的 planning/control.json，可分别设置
routing_workers（1–64）和 planning_workers（1–128），覆盖启动参数中的 workers。
例如两项都设为 40，则该实验后续路由和 Plan 生成的并发上限都是 40；不修改输入配置指纹。
控制文件在调度循环中重新读取；提高上限会允许继续提交任务，降低上限会等待已有任务自然结束。
显式指定 --control-file 时仍优先使用指定路径。队列容量统计同时计入这个运行时上限。

已运行的分类合并仍按各层的组顺序执行，不会因该设置产生 40 个合并请求。
处于分类阶段的实验进入后续路由/Plan 阶段时，会自动读取控制文件；当前合并请求无需重启。

## 开发检查

`python3 -m unittest discover -s tests -q` 覆盖配置、源码完整性、路由均衡、约束检查、Plan 导出和断点恢复。模型调用使用测试夹具。
