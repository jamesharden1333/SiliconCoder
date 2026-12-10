# 进度报告与调用用量统计

| 程序 | 说明 |
|---|---|
| [slang_plan_status.py](slang_plan_status.py) | Report persisted plan counts, keeping routing and unaccepted outputs separate. |
| [report_codex_usage.py](report_codex_usage.py) | Summarize recorded Codex CLI token usage for a bounded run window. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
