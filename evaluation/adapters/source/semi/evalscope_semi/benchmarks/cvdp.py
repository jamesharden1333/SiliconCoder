from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from evalscope.api.benchmark import BenchmarkMeta, DefaultDataAdapter
from evalscope.api.dataset import Sample
from evalscope.api.metric import Score
from evalscope.api.mixin.code_execution_sandbox_mixin import CodeExecutionSandboxMixin
from evalscope.api.registry import register_benchmark
from .sandbox_execution import sandbox_failure_metadata

from evalscope_semi.benchmarks.cvdp_official import (
    OFFICIAL_DATASET_REVISION,
    OFFICIAL_SOURCE_REVISION,
    evaluate_in_sandbox,
    extract_systemverilog,
    validate_case,
)


BENCHMARK_NAME = "cvdp_static_v1_1_0"
DATASET_ID = str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "cvdp_v1.1.0_nonagentic_code_generation_no_commercial")
GENERATION_DEFAULTS = {
    "thinking": None,
    "maxTokens": 32768,
    "temperature": 0,
    "timeout": 1200,
    "retries": 1,
}
SYSTEM_PROMPT = (
    "You are an expert RTL designer. Return synthesizable SystemVerilog that "
    "implements the requested module. Put the complete submission in fenced code blocks."
)


def _prompt(record: dict[str, Any]) -> str:
    value = str(record["input"]["prompt"])
    context = record["input"].get("context", {})
    if not context:
        return value
    files = "\n\n".join(
        f"Existing file `{path}`:\n```systemverilog\n{content}\n```"
        for path, content in context.items()
    )
    return f"{value}\n\n{files}"


@register_benchmark(
    BenchmarkMeta(
        name=BENCHMARK_NAME,
        pretty_name="CVDP Static v1.1.0 (Open-Source Simulator)",
        description=(
            "302 non-agentic SystemVerilog generation tasks from CVDP v1.1.0, "
            "scored with the frozen per-case cocotb/Icarus harnesses."
        ),
        dataset_id=DATASET_ID,
        subset_list=["default"],
        default_subset="default",
        prompt_template="{question}",
        system_prompt=SYSTEM_PROMPT,
        few_shot_num=0,
        metric_list=["acc", "pass@1"],
        tags=["Semiconductor", "Coding", "SystemVerilog", "CVDP", "Sandbox"],
        extra_params={"generation_defaults": GENERATION_DEFAULTS},
    )
)
class CvdpStaticAdapter(CodeExecutionSandboxMixin, DefaultDataAdapter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reformat_subset = True
        self._cases: dict[str, dict[str, Any]] = {}

    def load_from_disk(self, use_local_loader: bool = False):
        return super().load_from_disk(use_local_loader=True)

    def record_to_sample(self, record: dict[str, Any]) -> Sample:
        validate_case(record)
        case_id = str(record["id"])
        self._cases[case_id] = record
        output_paths = list(record["output"]["context"])
        return Sample(
            input=_prompt(record),
            target="",
            subset_key="default",
            metadata={
                "case_id": case_id,
                "categories": list(record.get("categories") or []),
                "output_paths": output_paths,
            },
        )

    def extract_answer(self, prediction: str, task_state: Any) -> str:
        return extract_systemverilog(prediction)

    def match_score(
        self,
        original_prediction: str,
        filtered_prediction: str,
        reference: str,
        task_state: Any,
    ) -> Score:
        metadata = task_state.metadata or {}
        case_id = str(metadata.get("case_id", ""))
        score = Score(
            prediction=original_prediction,
            extracted_prediction=filtered_prediction,
        )
        case = self._cases.get(case_id)
        if case is None:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = "CVDP case payload was not loaded"
            score.metadata = {"failure": "MissingCasePayload"}
            return score
        try:
            passed, details = evaluate_in_sandbox(self, filtered_prediction, case)
            score.value = {"acc": bool(passed), "pass@1": bool(passed)}
            score.explanation = f"Official CVDP harness: {'Passed' if passed else 'Failed'}"
            score.metadata = {
                "execution_method": "remote_sandbox",
                "evaluator": "cvdp-v1.1.0-official-harness",
                "official_source_revision": OFFICIAL_SOURCE_REVISION,
                "official_dataset_revision": OFFICIAL_DATASET_REVISION,
                **details,
            }
        except Exception as error:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = f"CVDP evaluation failed: {error}"
            score.metadata = {
                "execution_method": "remote_sandbox",
                **sandbox_failure_metadata(error),
            }
        return score
