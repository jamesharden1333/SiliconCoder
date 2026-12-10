# 候选 seed 选择、题型路由与路由复核

| 程序 | 说明 |
|---|---|
| [prepare_seed_candidates.py](prepare_seed_candidates.py) | Join summaries with dialog classifications and choose diverse candidates per class. |
| [select_task_seeds.py](select_task_seeds.py) | Apply broad task routing and emit one balanced seed file per task type. |
| [select_targeted_routing_candidates.py](select_targeted_routing_candidates.py) | Select unused sources that Codex already marked suitable for a target task. |
| [reconsider_task_routes.py](reconsider_task_routes.py) | Opt-in Codex re-review of alternate task opportunities; never edit live routing. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
