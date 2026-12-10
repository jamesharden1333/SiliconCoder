from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from evalscope.api.benchmark import BenchmarkMeta, DefaultDataAdapter
from evalscope.api.dataset import Sample
from evalscope.api.messages import ChatMessageAssistant, ChatMessageSystem, ChatMessageUser
from evalscope.api.metric import Score
from evalscope.api.mixin.code_execution_sandbox_mixin import CodeExecutionSandboxMixin
from evalscope.api.registry import register_benchmark
from .sandbox_execution import sandbox_failure_metadata

from evalscope_semi.benchmarks.picbench_official import (
    OFFICIAL_REVISION,
    evaluate_in_sandbox,
    extract_json,
    validate_case,
)


BENCHMARK_NAME = "picbench"
DATASET_ID = str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "picbench_official")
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
        pretty_name="PICBench",
        description="24 photonic integrated circuit netlist tasks scored with the official SAX frequency-response oracle.",
        dataset_id=DATASET_ID,
        subset_list=["default"],
        default_subset="default",
        prompt_template="{question}",
        system_prompt="",
        few_shot_num=1,
        metric_list=["acc", "pass@1"],
        tags=["Semiconductor", "Photonic", "Netlist", "PICBench", "Sandbox"],
        extra_params={"generation_defaults": GENERATION_DEFAULTS},
    )
)
class PicBenchAdapter(CodeExecutionSandboxMixin, DefaultDataAdapter):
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
            input=[
                ChatMessageSystem(content=record["input"]["system_prompt"]),
                ChatMessageUser(content=record["input"]["example_prompt"]),
                ChatMessageAssistant(content=record["input"]["example_response"]),
                ChatMessageUser(content=record["input"]["prompt"]),
            ],
            target="",
            subset_key="default",
            metadata={"case_id": case_id},
        )

    def extract_answer(self, prediction: str, task_state: Any) -> str:
        return extract_json(prediction)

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
            score.explanation = "PICBench case payload was not loaded"
            score.metadata = {"failure": "MissingCasePayload"}
            return score
        try:
            passed, details = evaluate_in_sandbox(self, filtered_prediction, case)
            score.value = {"acc": bool(passed), "pass@1": bool(passed)}
            score.explanation = f"Official PICBench SAX evaluator: {'Passed' if passed else 'Failed'}"
            score.metadata = {
                "execution_method": "remote_sandbox",
                "evaluator": "picbench-sax-0.13.3",
                "official_revision": OFFICIAL_REVISION,
                **details,
            }
        except Exception as error:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = f"PICBench evaluation failed: {error}"
            score.metadata = sandbox_failure_metadata(error)
        return score
