from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from evalscope.api.benchmark import BenchmarkMeta, DefaultDataAdapter
from evalscope.api.dataset import Sample
from evalscope.api.messages import ChatMessageUser
from evalscope.api.metric import Score
from evalscope.api.mixin.code_execution_sandbox_mixin import CodeExecutionSandboxMixin
from evalscope.api.registry import register_benchmark
from .sandbox_execution import sandbox_failure_metadata

from evalscope_semi.benchmarks.frozen_hdl import evaluate_in_sandbox, validate_case
from evalscope_semi.benchmarks.verilog_eval_v2_official import (
    OFFICIAL_REVISION,
    extract_verilog,
    official_prompt,
    prepare_official_candidate,
)


BENCHMARK_NAME = "verilog_eval_v2"
DATASET_ID = str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "verilog_eval_v2_official")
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
        pretty_name="VerilogEval v2",
        description=(
            "The 156 official HumanEval designs in both specification-to-RTL and "
            "code-completion formats, scored with the frozen Icarus v12 harness."
        ),
        dataset_id=DATASET_ID,
        subset_list=["spec-to-rtl", "code-complete-iccad2023"],
        default_subset="spec-to-rtl",
        prompt_template="{question}",
        system_prompt="",
        few_shot_num=0,
        metric_list=["acc", "pass@1"],
        tags=["Semiconductor", "Coding", "Verilog", "VerilogEval", "Sandbox"],
        extra_params={"generation_defaults": GENERATION_DEFAULTS},
    )
)
class VerilogEvalV2Adapter(CodeExecutionSandboxMixin, DefaultDataAdapter):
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
            input=[ChatMessageUser(content=official_prompt(record))],
            target="",
            subset_key=str(record["subset"]),
            metadata={"case_id": case_id, "task": record["subset"]},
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
            score.explanation = "VerilogEval case payload was not loaded"
            score.metadata = {"failure": "MissingCasePayload"}
            return score
        try:
            prepared_case, prepared_prediction = prepare_official_candidate(
                case, filtered_prediction
            )
            passed, details = evaluate_in_sandbox(
                self, prepared_prediction, prepared_case
            )
            score.value = {"acc": bool(passed), "pass@1": bool(passed)}
            score.explanation = f"Official VerilogEval v2 harness: {'Passed' if passed else 'Failed'}"
            score.metadata = {
                "execution_method": "remote_sandbox",
                "evaluator": "verilog-eval-v2-iverilog-v12",
                "official_revision": OFFICIAL_REVISION,
                **details,
            }
        except Exception as error:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = f"VerilogEval evaluation failed: {error}"
            score.metadata = sandbox_failure_metadata(error)
        return score
