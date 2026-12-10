# 批量模型执行、续跑及软件试验批次准备

| 程序 | 说明 |
|---|---|
| [run_codex_batch_plans.py](run_codex_batch_plans.py) | Resumable Codex-only routing/planning. Semantic content is never synthesized here. |
| [run_task_plans.py](run_task_plans.py) | Run resumable task routing and planning, with optional per-kind quotas. |
| [prepare_incremental_slang_batch.py](prepare_incremental_slang_batch.py) | Create an auditable incremental batch baseline and repair derived material hashes. |
| [prepare_yosys_pilot.py](prepare_yosys_pilot.py) | Build a source-hashed Yosys inventory and a diverse pilot routing pool. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
