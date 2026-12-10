# Plan 校验、拒绝结果复审及数据审计

| 程序 | 说明 |
|---|---|
| [validate_batch_plans.py](validate_batch_plans.py) | Source-grounded structural checks and public/private export; never execution proof. |
| [review_rejected_plans.py](review_rejected_plans.py) | Independently re-review rejected plans; never modify the live planning ledger. |
| [audit_slang_dataset.py](audit_slang_dataset.py) | Read-only ledger/source/publication audit. No models, builds, or behavior tests. |
| [audit_yosys_plans.py](audit_yosys_plans.py) | Deterministic read-only Yosys plan audit; never runs a model or a build. |

各脚本可直接通过本目录中的路径执行；跨目录公共模块继续经 `src/` 的兼容入口导入。
