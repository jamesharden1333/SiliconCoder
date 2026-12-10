import os
from pathlib import Path
from evalscope.api.benchmark import BenchmarkMeta
from evalscope.api.registry import register_benchmark

from evalscope_semi.benchmarks.frozen_adapter import FrozenSandboxAdapter
from evalscope_semi.official_prompts import VHDLBENCH_SYSTEM_PROMPT


@register_benchmark(BenchmarkMeta(
    name="vhdlbench", pretty_name="VHDLBench v1.1",
    description="206 VHDL generation tasks from the licensed frozen VHDLSuite v1.1 artifact.",
    dataset_id=str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "vhdlbench_v1_1_official"), subset_list=["rtllm", "verilog-eval"],
    default_subset="rtllm", prompt_template="{question}",
    system_prompt=VHDLBENCH_SYSTEM_PROMPT,
    few_shot_num=0, metric_list=["acc", "pass@1"],
    tags=["Semiconductor", "Coding", "VHDL", "Sandbox"],
    extra_params={"generation_defaults": {"thinking": None, "maxTokens": 32768, "temperature": 0, "timeout": 1200, "retries": 1}},
))
class VHDLBenchAdapter(FrozenSandboxAdapter):
    EVALUATOR = "vhdlbench-v1.1-official-vunit-ghdl"
    OFFICIAL_REVISION = "173e3771e92d2401bdec245e57863c3f5be6f0e6"
    EXTRACT_MODE = "vhdl"
    TIMEOUT = 20
