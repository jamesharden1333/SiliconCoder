# 四类任务 Prompt、规划输入包与功能实现材料

| 程序 | 说明 |
|---|---|
| [plan_debug.py](plan_debug.py) | Build one Debug planning prompt for each software source file. |
| [plan_code_completion.py](plan_code_completion.py) | Build one model-planning prompt for every seed assigned to code completion. |
| [plan_module_implementation.py](plan_module_implementation.py) | Build one model-planning prompt for every module-implementation seed. |
| [plan_feature_implementation.py](plan_feature_implementation.py) | Build feature-planning prompts from one anchor seed and two retrieved files. |
| [build_feature_materials.py](build_feature_materials.py) | Retrieve two summary-similar materials for every feature seed. |
| [batch_plan_packets.py](batch_plan_packets.py) | Evidence packets for Codex-authored routing and task plans; no semantic templates. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
