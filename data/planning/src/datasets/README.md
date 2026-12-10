# 已审核计划物化、批次汇总和数据去重

| 程序 | 说明 |
|---|---|
| [materialize_reviewed_plans.py](materialize_reviewed_plans.py) | Materialize explicit Codex decisions; no classification, routing, or planning heuristics. |
| [finalize_incremental_slang_batch.py](finalize_incremental_slang_batch.py) | Export and audit the exact records added after an incremental baseline. |
| [deduplicate_slang_dataset.py](deduplicate_slang_dataset.py) | Report or remove deterministic duplicate Slang tasks. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
