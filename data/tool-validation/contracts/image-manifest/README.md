# ImageManifest Contract

`zhiman.eval/image-manifest/1.1`：评测镜像的**自描述元数据**契约，回答三个问题——
"这个镜像是什么"（image）和"这个镜像里有哪些 Benchmark、各绑定哪些评测集"
（benchmarks[].datasets[]），以及“需要哪种 Runner Adapter 能力”（benchmarks[].execution）。

## 定位

- **产出方**：workload 镜像构建方。构建时从 `workload.yaml` 生成，写入镜像内固定
  路径 `/opt/eval/image-manifest.json`；可同时复制到 OCI annotation 便于免运行读取。
- **发布与消费方**：镜像发布者在 push 成功后，使用 registry 返回的不可变 digest
  注册到 eval-manager 资产注册表（`evaluation_images` / `image_benchmarks` /
  `benchmark_datasets`）。Unified Eval Control 只负责执行，不拥有、发现或注册镜像。
- **不包含**：镜像 digest（注册时由 registry 事实绑定）、具体控制面或集群绑定、
  运行结果（属 `run-result` / `case-result` 契约）。

## 语义要点

- `schema`：major 版本固定为 `1`。消费方必须**拒绝**不支持的 major 版本。
- `benchmarks[].key`：镜像内稳定 slug，与 image digest 组合作为注册幂等键。
- 注册以 digest 幂等；同一 `image.name:image.version` 不允许改绑另一 digest，内容变化必须升版本。
- `datasets[]` 为**绑定时刻快照**：`datasetId` 可选，允许引用尚未入库的评测集。
- `datasets[].evaluationMethod`：必须明确声明 `RULE` 或 `JUDGE_MODEL`；创建任务时会随完整执行参数一起固化，不能由前端猜测。
- `sourceUri` 只接受稳定的 `oss://` / `s3://` URI，禁止过期预签名 URL。
- `image.executionProfile`：STATIC 镜像可声明完整 Pod 的 requests/limits 与调度约束；
  Manager 创建任务时将其复制为不可变快照，Unified Eval Control 的容量准入和 Job
  都读取这份快照。资源总量必须包含 Runner 和结果收集 sidecar，旧镜像未声明时才
  使用 Backend 兼容默认值。
- `extensions`：未知扩展内容必须原样保留透传。根与 benchmark 级均设
  `additionalProperties: false`，新增字段必须走 `extensions` 或发布新 minor 版本。
- Agentic Benchmark 可在 `benchmarks[].extensions.agentic.taskImages` 声明配套题目
  镜像的 `registry` 与不可重写的发布 `tag`；需要按题目组装镜像时还可声明
  `template`。`tasksRoot`、`repoPath` 和 `testCommandPrefix` 用于冻结与该镜像
  release 配套的 Runner 布局。Manager 在创建任务时复制整个受校验声明，Control
  优先使用该快照；部署环境变量只兼容旧 manifest，不能改变已创建任务的执行内容。
- EvalScope 可在 `benchmarks[].extensions.evalscope.generationDefaults` 声明
  `thinking`、采样参数、System/User 覆盖模板和按角色排序的 `promptMessages`；动态
  adapter 使用带占位符的只读消息形状，并由 `supportsPromptOverride` 声明能否覆盖。
- 1.1 Benchmark 必须在 `benchmarks[].execution` 声明稳定的 `adapter`、`capability`
  与可用 `profiles`。同一 Runner 可以声明多个 adapter；控制面按能力匹配，UI 不得
  把镜像展示成某个控制面或集群的子资源。1.0 的私有 extensions 仅用于兼容读取。

## 文件

- `image-manifest.schema.json`：JSON Schema（draft 2020-12），wire-contract 权威。
- `../../workloads/terminal-bench-runner/image-manifest.json`：当前 AGENTIC Runner 示例。
- `examples/valid-minimal.json`：最小合法示例。
- `examples/invalid.json`：反例（非法 key slug、缺 dataset.version、预签名 URL）。

设计权衡与发现/注册流程见 `docs/image-manifest-design.md`。
