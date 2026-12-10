# 仓库获取、源码缓存与辅助源码读取

| 程序 | 说明 |
|---|---|
| [fetch_summary_repositories.py](fetch_summary_repositories.py) | Fetch every GitHub repository referenced by an address-summary Markdown file. |
| [batch_source_cache.py](batch_source_cache.py) | Verified local source mirror with bounded reads from the remote mount. |
| [batch_supporting_sources.py](batch_supporting_sources.py) | Attach at most two directly named dependencies as evidence, never build proof. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
