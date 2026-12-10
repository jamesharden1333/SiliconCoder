# V13 整体流程

本文档说明 V13 从原始知识树和 Chunk Metadata 到最终 SFT JSONL 的完整数据流、输入契约、
模型调用边界和运行方式。仓库只维护这一条主流程。

## 1. 核心原则

V13 对三类数据的职责做严格区分：

| 数据 | 职责 | 是否为原始输入 |
|---|---|---|
| Tree | 定义知识层级和 `chunk → leaf` 多标签归属 | 是 |
| Chunk Metadata | 提供 chunk 摘要、关键词、完整正文或正文定位信息 | 是 |
| Connectivity Graph | 表示同一棵树内由共享 chunk 建立的叶子连接 | 否，由 Tree 生成 |

Tree 是 chunk 节点归属的唯一事实来源。Chunk Metadata 中即使保留旧节点匹配字段，预处理时
也会将其删除；它不能覆盖 Tree。Graph 是可以随时从 Tree 重建的派生产物。

Graph 不决定哪些 leaf 或 anchor 可以采样。采样以唯一 chunk anchor 为单位：Tree 中每个
具有可用 Chunk Metadata 的 chunk 都可以作为 anchor，同一叶子可以在一批中贡献多个不同
chunk；多标签 chunk 只生成一次，并由 seed 确定性选择一个归属叶子。Graph 只负责
返回当前叶子的直接邻居，供后续构造局部候选库。

## 2. 总体数据流

```mermaid
flowchart TD
    A["Tree：node_with_chunks"] --> B["Tree 解析与结构校验"]
    B --> C["按共享 chunk 构建同树 Connectivity Graph"]

    D["Raw Chunk Metadata：summary_with_nodes"] --> E["Metadata 规范化"]
    E --> F["chunk_metadata.jsonl"]

    C --> G["dataset.json"]
    F --> G
    A --> G

    G --> H["采样叶子与 anchor chunk"]
    H --> I["获取当前叶子的所有直接邻居"]
    I --> J["收集关联叶子下的所有 chunks"]
    J --> K["局部粗排 Top-40"]
    K --> L["加载完整 Chunk Content"]

    L --> M["调用 1：完整正文纯精排，选择 0～15"]
    M --> N["调用 2：生成前门控 + 证据组合计划"]
    N --> O["调用 3：生成 QA"]
    O --> P["确定性格式与引用校验"]
    P --> Q["调用 4：独立语义与时效 Verify"]

    Q --> R{"Verify 结果"}
    R -->|"pass"| S["最终 V13 SFT JSONL"]
    R -->|"repair"| T["应用明确修复并再次 Verify"]
    R -->|"reject"| U["依据拒绝原因重新生成并再次 Verify"]
    S --> V["可选：CoT 路由与合成"]
```

## 3. 原始输入

### 3.1 Tree

Tree 根目录下递归存放一个或多个 `final_tree.jsonl`。每行是一个节点，父子关系由
`node_id` 和 `parent_id` 表示；不要求固定的 `*/runs/*/` 目录包装。

```json
{
  "node_id": "SEMITC2026_002435",
  "parent_id": "SEMITC2026_001427",
  "level": "L5",
  "name_zh": "丁基橡胶边缘密封材料",
  "name_en": "Butyl-Rubber Edge Sealing Material",
  "description": "……",
  "chunk_id": [
    "processed_lake/.../document_chunks.jsonl::chunk_000001"
  ]
}
```

叶子节点根据结构计算：没有任何节点把当前 `node_id` 作为 `parent_id`，当前节点即为叶子。
叶子可以位于不同层级。`chunk_id` 数组可以为空；同一个 chunk 可以出现在多个叶子中。

### 3.2 Raw Chunk Metadata

原始 Metadata 可以是：

- `summary_with_nodes/` 目录；
- 单个 JSONL；
- 用于迁移的 `.tar` 或 `.tar.gz`。

tar 只是传输和历史归档格式，不是 QA 运行时接口。原始记录至少应有 `chunk_id`；生成阶段
真正可用的记录还需要 summary，以及以下正文来源之一：

- 内联 `content`；
- `source_path` + 正整数 `chunk_sequence`。

预处理兼容历史拼写 `spurce_path`，输出时统一为 `source_path`。

## 4. 数据预处理

正常情况下使用一个命令同时规范化 Metadata 并生成 Graph：

```bash
python scripts/preprocess_dataset.py \
  --tree-root /path/to/node_with_chunks \
  --raw-chunk-metadata /path/to/summary_with_nodes \
  --output-dir data/datasets/current
```

输出目录：

```text
data/datasets/current/
├── dataset.json
├── chunk_metadata.jsonl
├── connectivity_graph.json
├── preprocess_report.json
└── chunk_metadata_rejected.jsonl   # 仅存在异常记录时生成
```

### 4.1 Chunk Metadata 规范化

预处理器递归扫描所有 `*.jsonl`，包括文件名恰好为 `chunks.jsonl` 的文件。每行使用完整的
`json.loads()` 解析，不依赖 JSON 字段顺序、字段间空格、`hybrid_candidates` 或特定文件名。

标准输出一行一个 chunk：

```json
{
  "schema_version": "chunk-metadata-v1",
  "chunk_id": "...::chunk_000001",
  "chunk_sequence": 1,
  "summary": "……",
  "key_words": ["keyword-1", "keyword-2"],
  "source": "document_chunks.jsonl",
  "source_path": "oss://bucket/path/document_chunks.jsonl",
  "content": null,
  "metadata_origin": "relative/path/chunks.jsonl"
}
```

旧版 `hybrid_candidates`、`fine_match`、`reranked_matches` 和模型运行信息不会进入标准文件。
重复 chunk、冲突记录、非法 JSON、缺少 `chunk_id` 等问题会写入报告和拒绝文件。

如果只需要构建 Metadata，可以单独运行：

```bash
python scripts/build_chunk_metadata.py \
  --source /path/to/summary_with_nodes \
  --output /path/to/chunk_metadata.jsonl
```

### 4.2 Connectivity Graph

Graph 只由 Tree 叶子的多标签 `chunk_id` 归属构建：

```text
同一个 chunk 同时属于 leaf A 和 leaf B
    ↓
leaf A 与 leaf B 建立无向边
    ↓
shared_chunk_ids 保存建边证据
```

默认 `edge_scope=intra-tree`：不同 Tree 之间永远不建边。多个共享 chunk 只形成一条边，
但所有共享 chunk ID 都作为边证据保留。

也可以单独运行：

```bash
python scripts/build_connectivity_graph.py \
  --tree-root /path/to/node_with_chunks \
  --edge-scope intra-tree \
  --output /path/to/connectivity_graph.json
```

### 4.3 Dataset Manifest

`dataset.json` 是 QA 运行时唯一的数据入口：

```json
{
  "schema_version": "connected-qa-dataset-v1",
  "tree_root": "/path/to/node_with_chunks",
  "chunk_metadata": "chunk_metadata.jsonl",
  "connectivity_graph": "connectivity_graph.json",
  "preprocess_report": "preprocess_report.json",
  "edge_scope": "intra-tree"
}
```

Manifest 中位于数据集目录内的产物使用相对路径；外部 Tree 可以使用绝对路径。

## 5. QA 准备阶段

准备阶段读取 `dataset.json` 后依次执行：

1. 解析全部 Tree，建立 `leaf_to_chunks` 和 `chunk_to_leaves`；
2. 校验 Graph 的叶子集合、边范围和 `shared_chunk_ids` 是否与 Tree 一致；
3. 从标准 Metadata 中读取 Tree 涉及的 chunk；
4. 自动排除缺少 summary 或完整正文定位信息的 chunk；
5. 从所有剩余 `(leaf, chunk)` 归属中按唯一 chunk anchor 采样；同一叶子可被多次抽中，
   同一 chunk 在一批中只生成一次，不使用 Graph 做准入过滤；
6. 对当前叶子 `L`，读取 Graph 中 `L` 的所有直接邻居，与 anchor `c` 是否参与建边无关；
7. 收集这些直接邻居下的所有 chunk，去重并排除 `c`；
8. 在该局部库中使用摘要/关键词 TF-IDF 与 BM25 粗排 Top-40；
9. 没有邻居或候选时跳过粗排，保留 current-only 生成路径；
10. 根据内联 `content` 或 `source_path + chunk_sequence` 加载完整正文；
11. 保存 target、候选池、粗排、正文和 source manifest。

粗排不是全局召回。Graph 只决定相关节点及候选范围，不决定采样资格，也不直接作为语义
相关性分数。

## 6. 三次生成调用

### 调用 1：纯精排

输入 current 和 Top-40 候选的完整 content。模型只判断直接技术关系、信息增量和冗余，
自动选择 0～15 个候选并给出双方原文 bridge quote。候选为空时该调用无需执行。

该调用不判断是否出题，不决定 `requires_reasoning`，也不生成证据组合计划。

### 调用 2：生成前门控与证据组合计划

输入调用 1 的有序候选，完成：

- current 是否真正匹配当前叶子；
- 是否能形成来源独立、自包含、可迁移的问题；
- current-only 是否已经充分；
- 哪些候选能共同支持同一个最终答案；
- 是否存在跨主题拼接、无效比较、来源绑定或答案泄漏；
- 输出最小充分候选池和唯一 `final_answer_slot`。

候选池不是必用清单。生成器可以只使用其中真正有贡献的最小子集。

### 调用 3：QA 生成

生成器只能使用 current 和门控放行的候选池。要求：

- 问题只有一个核心任务和一个最终答案槽；
- 问题不依赖“本文、上图、Chapter 7、表 3”等来源坐标；
- 不把跨领域对象强行比较；
- 不在题干中泄露决定性答案；
- 每个答案 claim 都引用逐字 evidence quote；
- `used_chunk_ids` 等于实际引用的 chunk，而不是候选池全集。

生成后的本地契约校验会拒绝非法 JSON、无效引用、越权 chunk 和明显的自包含问题。

## 7. 独立 Verify

Verify 是 QA 生成完成后的独立模型调用，不与精排或生成前门控合并。它检查：

- claim 是否被引用原文支持、矛盾或证据不足；
- 来源与 QA 是否符合独立科学知识，包括公式、算术、量纲、单位、条件、方向、机制和内部一致性；
- 答案是否忠实、完整，是否引入材料外事实；
- article/source binding 和教材、章节、图表坐标；
- 多问题罗列、跨主题错拼和无效比较；
- answer leakage；
- 稳定经典方法与一次性论文实验的区别；
- 旧资料是否被错误包装成当前产业、标准、软件或工艺现状；
- 历史时间锚是否能在 claim 引用中找到证据。

输出分为 `pass`、`repair` 和 `reject`。科学正确性层允许外部知识用于检查和否决，但不能替代
claim 的来源支持，也不能把来源外事实补写进训练答案。Verify 不负责重新判断 `requires_reasoning`。

## 8. 正常运行方式

Base URL 和 API key 只通过环境变量提供：

```bash
export OPENAI_BASE_URL='https://your-openai-compatible-endpoint/v1'
export OPENAI_API_KEY='...'
```

完成预处理后，一条命令执行准备、生成、Verify 和 pass-only 固化：

```bash
python scripts/run_pipeline.py \
  --dataset data/datasets/current/dataset.json \
  --run-dir runs/experiment_001 \
  --count 100 \
  --seed 2026081501 \
  --base-url "$OPENAI_BASE_URL" \
  --api-key-env OPENAI_API_KEY
```

可调参数包括：

```text
--coarse-top-k       局部粗排数量，默认 40
--rerank-max-k       纯精排最多保留数量，默认 15
--prepare-workers    正文准备并发
--generate-workers   三次生成调用并发
--verify-workers     独立 Verify 并发
--stop-after         显式停在 prepare/generate/verify/finalize
```

## 9. 运行产物

```text
runs/experiment_001/
├── pipeline_config.json
├── 01_prepared/
│   ├── 00_run_config.json
│   ├── 01_input_scan_stats.json
│   ├── 02_sampled.jsonl
│   ├── 02_sampling_plan_summary.json
│   └── samples/NNNN/
│       ├── 03_target.json
│       ├── 04_candidate_pool.jsonl
│       ├── 05_coarse_recall_top40.json
│       ├── 05_rerank_input_top40.json
│       └── 09_source_fetch_manifest.json
├── 02_generated/
│   ├── samples/NNNN/
│   │   ├── 06_pure_rerank_prompt.txt
│   │   ├── 08_reranked_auto.json
│   │   ├── 09_gate_plan_prompt.txt
│   │   ├── 10c_relevance_gate.json
│   │   ├── 10_generation_bundle_auto.json
│   │   ├── 11_qa_prompt.txt
│   │   └── 13_final_qa.json
│   ├── final_qa_generated.jsonl
│   ├── generation_skipped.jsonl
│   └── errors.jsonl
├── 03_verified/
│   ├── verification_pass.jsonl
│   ├── verification_repair.jsonl
│   ├── verification_reject.jsonl
│   └── verification_summary.json
└── 04_final/
    ├── parts/
    │   ├── manifest.json
    │   └── part-000001.jsonl
    ├── v13.jsonl
    ├── v13_verify.jsonl
    ├── review_100.jsonl
    └── selection_manifest.json
```

端到端入口只将 Verify pass 的记录固化；因此最终条数可能少于请求生成条数。repair/reject
需要通过专用脚本处理并重新 Verify，不能直接进入最终数据。

Verify 默认关闭模型内部 thinking，端到端入口也会显式传入 `--disable-thinking`。
每累计 100 条 Verify pass，会在 `04_final/parts/` 原子发布一个不可变 V13 JSONL part；
最后不足 100 条的 part 在 Verify 正常结束时发布。Q-only 可只消费已出现的正式 part 文件。

最终 QA 的 `knowledge.anchor_node_id` 记录 anchor 所属叶节点，
`knowledge.used_evidence_node_ids` 记录实际采用的其他证据叶节点；
`retrieval.used_evidence_chunk_leaf_nodes` 进一步保留每个已用证据 chunk 到叶节点的对应关系。

## 10. 修复、重生成与恢复

Verifier 提供明确修复文本时使用 `prepare_qa_repairs.py`；需要重新生成时使用
`regenerate_qa_rejects.py`。两类结果都必须重新调用 `verify_qa_batch.py`。

各阶段会保存输入、prompt、原始模型响应、校验结果和错误文件。再次运行同一目录时可复用
已经完整落盘的结果；API 请求已经发出但响应未可靠落盘时，不应把不确定结果直接加入最终
数据。

### 10.1 Task Blueprint QA 入口

已经完成任务规划的 Coding 数据可以跳过 chunk-centric 的 recall/rerank/gate 三步。原始 chunks
只参与上游 Task Blueprint 生成。下游一次调用同时生成 Question 与 Answer；先做 **题面泄答案
（leakage）** 判断，再由 Blueprint 只冻结 Question，Answer 由 Code Validation（`validate.sh`）
循环验收和回修，编译通过后再跑 consistency / accuracy / difficulty。关闭模型 thinking；Question
在 Answer 修正循环中保持字节级不变。

```bash
python scripts/run_blueprint_qa_pipeline.py \
  --blueprints-jsonl /path/to/02_task_blueprint.jsonl \
  --skills-jsonl /path/to/01_node_skill.jsonl \
  --validation-catalog configs/blueprint_validation_catalog.json \
  --code-validation-config configs/code_validation.json \
  --adapter-config configs/code_validation.adapters.yml \
  --qa-judges-config configs/qa_judges.json \
  --run-dir runs/blueprint_qa_001 \
  --model gpt-5.4 \
  --max-code-repairs 3
```

`--stop-after generate|leakage|verify_question|code_validate|qa_judges` 可停在某一段。

执行路径为：

```text
Knowledge tree + source chunks
  -> 生成 Task Blueprint
  -> 仅用 Task Blueprint 同次生成 Question + Answer
  -> judge_blueprint_qa_batch.py --when after_generate：leakage（题面是否写出了答案）
  -> 泄漏：qa_regeneration_required.jsonl，不修 Answer
  -> verify_blueprint_qa_batch.py 只判断 Question（不判断 Answer）
  -> Question 不可冻结：qa_regeneration_required.jsonl
  -> Question 冻结后：validate_blueprint_answers.py 跑 validate.sh
  -> 失败：repair_blueprint_answers.py 只修 Answer，再 validate
  -> compile pass 后：consistency / accuracy（不通过则剔除 SFT）+ difficulty（只打标）
  -> pass-only 固化
```

`repair_blueprint_answers.py` 读取 Code Validation 报错，由独立 Answer Reviser 生成新答案，随后
再次跑 `validate.sh`。每轮保存 Question 哈希、前后 Answer 哈希和 validate 产物。QA Generator、
Question Verifier、Answer Reviser 和 QA judges 均不接收 raw source chunks；`source_chunks` 只作为
Blueprint 的溯源字段保留在审计数据中。

`configs/qa_judges.json` 控制 judge 顺序与失败路由：leakage 失败整题重出；consistency / accuracy
失败不进 SFT；difficulty 默认只重标 D1–D4。独立跑：

```bash
python scripts/judge_blueprint_qa_batch.py \
  --input-jsonl path/to/candidates.jsonl \
  --run-dir runs/blueprint_qa_001/02_leakage \
  --when after_generate \
  --dry-run
```

`configs/blueprint_validation_catalog.json` 是教师侧验证目录，记录软件版本、User Guide/解析/树
公开文档链接、chunk 切分规则与校验器路由。生成和审题阶段都按各自的输入合同读取材料。

Code Validation 不绑某一台机器。策略在 `configs/code_validation.json`（软件 → `validate.sh`
与物化类型），运输在 `configs/code_validation.adapters.json` 或同名 `.yml`。实现见
`clients/validation_adapter.py`。操作上下文见 [CODING_SYNTHESIS_CONTEXT.md](CODING_SYNTHESIS_CONTEXT.md)。

## 11. 可选 CoT

CoT 只对最终通过 Verify 的 V13 QA 执行：

```bash
python scripts/run_cot_routing.py \
  --input-jsonl runs/experiment_001/04_final/v13.jsonl \
  --run-dir runs/experiment_001/04_final/cot \
  --cot-ratio 1.0 \
  --route-ratios q_only=1,hack_long_thought=0,leiyu=0 \
  --dry-run
```

默认将全部 QA 路由到 `q_only`。基础 V13 QA 不包含合成 CoT，CoT 路由不会回写原始 QA。

Q-only 路由中的 `status=reject` 可以在不覆盖原始产物的情况下修复并重新审核：

```bash
python scripts/repair_rejected_cot.py \
  --run-dir runs/experiment_001/04_final/cot
```

默认输出位于 `<run-dir>/repaired/`。脚本逐字复用原 `instruction.txt` 及原实现的 Prompt 拼接与
JSON/长度失败追问方式，只把当前样本的原问题、CoT/answer 和 supporting claims 填入原模板；
`cot` 与 `answer` 仍分别执行 90%～110% 字符数约束。候选生成后重新调用只读
claim/evidence gate。只有 reviewer 判为 `pass` 的修复才替换到新 audit 并进入训练导出；其他
记录仍保留原 reject。调用中断后用 `--resume` 复用已落盘响应。

## 12. 数据契约版本

| 契约 | 当前版本 |
|---|---|
| Dataset manifest | `connected-qa-dataset-v1` |
| Chunk Metadata | `chunk-metadata-v1` |
| QA contract | `semiconductor-connected-qa-v13` |
| Verify schema | `claim-semantic-v10` |
| CoT envelope | `semiconductor-connected-qa-v13-cot` |

代码和数据契约版本集中定义在 `version.py`。完整 prompt 与质量约束见 `V13.md`。
