from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from evalscope.api.benchmark import BenchmarkMeta, DefaultDataAdapter
from evalscope.api.dataset import Sample
from evalscope.api.metric import Score
from evalscope.api.mixin.code_execution_sandbox_mixin import CodeExecutionSandboxMixin
from evalscope.api.registry import register_benchmark
from .sandbox_execution import sandbox_failure_metadata

from evalscope_semi.benchmarks.frozen_hdl import evaluate_in_sandbox, validate_case
from evalscope_semi.benchmarks.verilog_eval_v2_official import extract_verilog


BENCHMARK_NAME = "archxbench_v1_5"
DATASET_ID = str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "archxbench_v1_5_official")
OFFICIAL_REVISION = "0db0d0de25aad5238393d51bd97ce952e579fa1a"
SUBSETS = ["level-0", "level-1a", "level-1b", "level-1c", "level-2", "level-3", "level-4", "level-5", "level-6"]
GENERATION_DEFAULTS = {
    "thinking": None,
    "maxTokens": 32768,
    "temperature": 0,
    "timeout": 1200,
    "retries": 1,
}


@register_benchmark(
    BenchmarkMeta(
        name=BENCHMARK_NAME,
        pretty_name="ArchXBench v1.5",
        description="71 hierarchical Verilog design tasks scored with the official ArchXBench v1.5 testbenches.",
        dataset_id=DATASET_ID,
        subset_list=SUBSETS,
        default_subset="level-0",
        prompt_template="{question}",
        system_prompt="You are an expert RTL designer. Return only the complete synthesizable Verilog implementation requested by the specification.",
        few_shot_num=0,
        metric_list=["acc", "pass@1"],
        tags=["Semiconductor", "Coding", "Verilog", "ArchXBench", "Sandbox"],
        extra_params={"generation_defaults": GENERATION_DEFAULTS},
    )
)
class ArchXBenchAdapter(CodeExecutionSandboxMixin, DefaultDataAdapter):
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
        return Sample(
            input=str(record["input"]["prompt"]),
            target="",
            subset_key=str(record["subset"]),
            metadata={"case_id": case_id, "level": record["subset"]},
        )

    def extract_answer(self, prediction: str, task_state: Any) -> str:
        return extract_verilog(prediction)

    def match_score(
        self,
        original_prediction: str,
        filtered_prediction: str,
        reference: str,
        task_state: Any,
    ) -> Score:
        del reference
        case_id = str((task_state.metadata or {}).get("case_id", ""))
        score = Score(
            prediction=original_prediction,
            extracted_prediction=filtered_prediction,
            main_score_name="pass@1",
        )
        case = self._cases.get(case_id)
        if case is None:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = "ArchXBench case payload was not loaded"
            score.metadata = {"failure": "MissingCasePayload"}
            return score
        try:
            passed, details = evaluate_in_sandbox(self, filtered_prediction, case, timeout=240)
            score.value = {"acc": bool(passed), "pass@1": bool(passed)}
            score.explanation = f"Official ArchXBench v1.5 harness: {'Passed' if passed else 'Failed'}"
            score.metadata = {
                "execution_method": "remote_sandbox",
                "evaluator": "archxbench-v1.5-official-harness",
                "official_revision": OFFICIAL_REVISION,
                **details,
            }
        except Exception as error:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = f"ArchXBench evaluation failed: {error}"
            score.metadata = sandbox_failure_metadata(error)
        return score
