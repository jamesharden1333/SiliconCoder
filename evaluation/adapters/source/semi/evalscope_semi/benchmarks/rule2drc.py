import os
from pathlib import Path
from evalscope.api.benchmark import BenchmarkMeta
from evalscope.api.registry import register_benchmark

from evalscope_semi.benchmarks.frozen_adapter import FrozenSandboxAdapter


@register_benchmark(BenchmarkMeta(
    name="rule2drc", pretty_name="Rule2DRC",
    description=(
        "1,000 KLayout DRC-script tasks scored on all 13,921 labeled GDS testcases "
        "using a frozen verifier compatible with the published dataset metric."
    ),
    dataset_id=str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "rule2drc_official"), subset_list=["default"], default_subset="default",
    prompt_template="{question}", system_prompt="Return only the complete KLayout DRC Ruby runset.",
    few_shot_num=0, metric_list=["acc", "pass@1"],
    tags=["Semiconductor", "PhysicalDesign", "DRC", "KLayout", "Sandbox"],
    extra_params={"generation_defaults": {"thinking": None, "maxTokens": 32768, "temperature": 0, "timeout": 1200, "retries": 1}},
))
class Rule2DRCAdapter(FrozenSandboxAdapter):
    EVALUATOR = "rule2drc-published-metric-compatible-klayout-gds"
    OFFICIAL_REVISION = "1d011cf79d66c903e1192059e2bf46a355b06b0a"
    EXTRACT_MODE = "ruby"
    TIMEOUT = 1800
