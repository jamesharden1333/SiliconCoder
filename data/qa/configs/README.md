# Data-syn 配置入口

配置文件是运行合同的唯一入口。Python 代码读取这些文件，软件、版本、fixture、文件后缀和 adapter 由配置声明。

| 文件 | 作用 |
|---|---|
| `blueprint_validation_catalog.json` | 每个软件的 公开 Guide、chunk 策略、验证路线和验证等级 |
| `blueprint_project_contracts.json` | Blueprint V2 默认工程合同：上下文文件、学生文件、入口、工作目录和输出 |
| `code_validation.json` | `validate.sh` 路由、物化方式、后缀、timeout 和结果判定 |
| `code_validation.adapters.json` | local/remote adapter 的主机与工作目录参数；凭据通过环境变量注入 |
| `blueprint_gen_prompts.json` | Blueprint 生成与审查的 system prompt。**只有用 `--prompt-file` 传给 `scripts/run_guide_blueprint_gen.py` 才生效**；不传就用脚本里的代码常量。文件初值与代码常量逐字相同（`tests/test_blueprint_gen_prompts.py` 守这条），未知键会被脚本拒绝而不是静默忽略 |

优先级顺序：

1. Blueprint 内的 `project_contract` 覆盖软件默认合同。
2. `blueprint_project_contracts.json` 提供软件默认合同。
3. `code_validation.json` 提供执行器路由和物化实现。
4. `code_validation.adapters.json` 只提供执行位置，不改变任务语义。

KLayout 当前使用 `klayout-runset/validate.sh`；`klayout/validate.sh` 保留为版图数据 round-trip 路由。KLayout 的默认 `answer.<task-suffix>` 通过 `path_pattern` 选择 `.drc/.lvs/.rb/.py/.lym`，让任务语义决定学生文件类型。所有新增软件先补合同、最小 fixture 和负例，再加入覆盖配额。
