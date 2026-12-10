# 调用模型生成文件功能摘要

| 程序 | 说明 |
|---|---|
| [summarize_code.py](summarize_code.py) | Summarize source files with an OpenAI-compatible chat-completions API. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。

摘要请求默认累计三次生成/解析/响应字段失败后丢弃该文件任务，错误会反馈给下一次生成。
原始响应与持久化计数保存在输出目录的 summary_generation/；summaries.discarded.jsonl
记录终态拒绝，恢复时不会重新调用已耗尽预算的同一任务。其余文件继续执行。
