# 摘要前置过滤、源码清点和候选资格检查

| 程序 | 说明 |
|---|---|
| [prepare_summary_sources.py](prepare_summary_sources.py) | Preserve and categorize every source before selecting summary inputs. |
| [prepare_batch_inventory.py](prepare_batch_inventory.py) | Inventory source evidence; eligibility is mechanical, never semantic routing. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
