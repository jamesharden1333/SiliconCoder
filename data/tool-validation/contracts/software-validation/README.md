# Software validation result

`software-validation-result.schema.json` defines the current `1.2` stdout and
persisted `result.json` contract emitted by `software-validate`.

- stdout contains exactly one compact JSON object after a validation attempt;
- live compiler, simulator, solver, and test diagnostics go to stderr;
- `tests` contains individual unit tests when a native xUnit/case report exists;
- tools without a unit-test concept are represented by one validation case;
- a failed invocation includes bounded structured entries in `errors` whenever
  validation reached the unified command;
- `failure` separates answer, environment, task, transient, and unknown failures
  and provides an explicit retry/repair route;
- `failure.category` is the stable machine branch: `code_error`,
  `dependency_missing`, `infrastructure_error`, or `timeout`;
- `validation_level=compile_execution` and
  `semantic_validation=not_performed` identify the minimum validation path;
  optional caller-supplied tests or assertions use an explicit higher level;
- the command exit status equals `exit_code`.

The CLI accepts legacy tool-level `1.0`/`1.1` results and normalizes them to
`1.2`. A legacy failure that cannot be classified reliably is emitted as
`unknown / legacy_unclassified / manual_review`. The previous schema remains at
`software-validation-result-1.1.schema.json` for consumers during migration.

Tool-native reports remain the detailed source of truth and are referenced by
`artifact` or `workload_result` rather than copied wholesale into stdout.

The minimum contract proves only that extracted Answer files can be processed
by the fixed-version tool. It does not claim that a layout implements the
Question, that RTL is functionally correct, or that missing per-question
fixtures should block the Answer. Trusted testbenches and semantic assertions
may be supplied explicitly; validators do not generate them.

Examples:

- `examples/cocotb-pass.json`: one native xUnit test passes;
- `examples/compile-failure.json`: compilation fails with a structured error;
- `examples/environment-failure.json`: a validator dependency is missing and
  Answer repair is intentionally blocked.
