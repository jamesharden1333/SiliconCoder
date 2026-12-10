# Evaluation

Use the EvalScope adapters to evaluate generated code against each benchmark's test cases. The adapters register the datasets, specify how to extract a model's answer, and select the verifier.

| Component | Implementation |
| --- | --- |
| HDL, netlist and layout benchmarks | [EvalScope registrations](adapters/source/semi/evalscope_semi/benchmarks/) |
| Python-embedded HDL | [PyHDL-Eval adapter](adapters/source/pyhdl/evalscope_semi_pyhdl/benchmark.py) |
| Benchmark subsets and inference parameters | [settings.json](settings.json) |

Configure the evaluation runner with the settings for the selected benchmark. Use the benchmark's dataset and execution environment. For example, the [Rule2DRC adapter](adapters/source/semi/evalscope_semi/benchmarks/rule2drc.py) extracts a Ruby runset and sends it to a KLayout verifier.

## Score saved NetlistBench predictions

Run the standalone scorer with Python 3.10 or newer. It uses the same structural, recognition and equivalence checks as the EvalScope adapter.

```bash
python3 evaluation/run_netlistbench.py \
  --cases evaluation/examples/netlistbench/cases.jsonl \
  --predictions evaluation/examples/netlistbench/predictions.jsonl > verdicts.jsonl
```

The included examples yield **2/3 passed**. The recognition example deliberately predicts 3k for a 2k resistor. Supply your benchmark cases and model predictions to score a full run.

The cases file uses the adapter's frozen JSONL records. Each prediction row contains a case `id` and the final model answer in `prediction`. IDs must match the cases exactly. Output contains one verdict per case, with aggregate accuracy on standard error.

For a minimal judgment example, the following two records illustrate the input files. A case with `{"id":"demo","kind":"judgment","case":{"judgment_label":{"expected_answer":"yes"}}}` passes with `{"id":"demo","prediction":"yes"}`. For edit tasks, supply the expected SPICE netlist and case metadata in the benchmark record. Recognition tasks carry the expected response and task-specific circuit representation.

For the EvalScope integrations, set `SILICONCODER_BENCHMARK_DIR` to the parent of your local benchmark datasets. The HDL adapters also require an EvalScope sandbox with the toolchain for the chosen benchmark.
