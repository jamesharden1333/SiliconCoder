import os
from pathlib import Path
from evalscope.api.benchmark import BenchmarkMeta
from evalscope.api.registry import register_benchmark

from evalscope_semi.benchmarks.frozen_adapter import FrozenSandboxAdapter


SUBSETS = ["verilog", "pymtl", "pyrtl", "myhdl", "migen", "amaranth"]


@register_benchmark(
    BenchmarkMeta(
        name="pyhdl_eval",
        pretty_name="PyHDL-Eval",
        description=(
            "The official 168 hardware-design problems evaluated in Verilog and "
            "five Python-embedded HDL languages."
        ),
        dataset_id=str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "pyhdl_eval_official"),
        subset_list=SUBSETS,
        default_subset="pymtl",
        prompt_template="{question}",
        system_prompt="",
        few_shot_num=0,
        metric_list=["acc", "pass@1"],
        tags=["Semiconductor", "Coding", "Python", "Verilog", "PyHDL", "Sandbox"],
        extra_params={
            "generation_defaults": {
                "thinking": None,
                "maxTokens": 130000,
                "temperature": 0,
                "timeout": 1200,
                "retries": 1,
            }
        },
    )
)
class PyHDLEvalAdapter(FrozenSandboxAdapter):
    EVALUATOR = "pyhdl-eval-v1.1-official-harness"
    OFFICIAL_REVISION = "0295ec4dd1d638d4d648df78542089355cb76d1c"
    EXTRACT_MODE = "code"
    TIMEOUT = 90
