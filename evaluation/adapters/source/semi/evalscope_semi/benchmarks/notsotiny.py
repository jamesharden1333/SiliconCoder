import os
from pathlib import Path
from evalscope.api.benchmark import BenchmarkMeta
from evalscope.api.registry import register_benchmark

from evalscope_semi.benchmarks.frozen_adapter import FrozenSandboxAdapter


SHUTTLES = [
    "ttgf0p2", "ttgf0p3", "ttgf26a", "ttgf26b", "ttihp0p4",
    "ttihp26a", "ttsky25b", "ttsky26a", "ttsky26b",
]


@register_benchmark(BenchmarkMeta(
    name="notsotiny", pretty_name="NotSoTiny 26-07 (Strict Timeout)",
    description=(
        "1,146 Tiny Tapeout module-completion tasks scored by syntax and Yosys formal "
        "equivalence, with verifier timeouts scored as failures instead of passes."
    ),
    dataset_id=str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "notsotiny_26_07"), subset_list=SHUTTLES,
    default_subset="ttsky26b", prompt_template="{question}",
    system_prompt="",
    few_shot_num=0, metric_list=["acc", "pass@1"],
    tags=["Semiconductor", "Coding", "Verilog", "Formal", "Sandbox"],
    extra_params={"generation_defaults": {"thinking": None, "maxTokens": 130000, "temperature": 0, "timeout": 1200, "retries": 1}},
))
class NotSoTinyAdapter(FrozenSandboxAdapter):
    EVALUATOR = "notsotiny-derived-strict-timeout-yosys-equivalence"
    OFFICIAL_REVISION = "c561f340e86f522033be5c33d4f2668e375c3260"
    EXTRACT_MODE = "notsotiny"
    TIMEOUT = 900
