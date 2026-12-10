# 文件/软件上下文、共用 Prompt 和规划基础工具

| 程序 | 说明 |
|---|---|
| [file_context.py](file_context.py) | Infer and normalize file metadata used by task planners. |
| [software_context.py](software_context.py) | Software background and compact Debug candidate catalogs. |
| [prompt_templates.py](prompt_templates.py) | Task-specific instructions used to build planning prompts. |
| [planner_common.py](planner_common.py) | Shared input and source-packet helpers for the four prompt builders. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
