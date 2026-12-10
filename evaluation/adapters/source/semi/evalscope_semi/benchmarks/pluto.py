import os
from pathlib import Path
from evalscope.api.benchmark import BenchmarkMeta
from evalscope.api.registry import register_benchmark

from evalscope_semi.benchmarks.frozen_adapter import FrozenSandboxAdapter


@register_benchmark(BenchmarkMeta(
    name="pluto", pretty_name="Pluto Functional-Only (Yosys/Sky130)",
    description=(
        "116 Pluto Yosys/Sky130 designs scored only for functional correctness; "
        "the official area, delay, power, and eff@k metrics are not included."
    ),
    dataset_id=str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "pluto_yosys_sky130"), subset_list=["easy", "medium", "hard"],
    default_subset="easy", prompt_template="{question}",
    system_prompt="Return only the complete optimized Verilog module named opt_model.",
    few_shot_num=0, metric_list=["acc", "pass@1"],
    tags=["Semiconductor", "Coding", "Verilog", "PPA", "Sandbox"],
    extra_params={"generation_defaults": {"thinking": None, "maxTokens": 32768, "temperature": 0, "timeout": 1200, "retries": 1}},
))
class PlutoAdapter(FrozenSandboxAdapter):
    EVALUATOR = "pluto-derived-functional-only-testbench"
    OFFICIAL_REVISION = "ff0e2b4620488fd55d6fb51b0355820d90932722"
    EXTRACT_MODE = "verilog"
    TIMEOUT = 180
