from __future__ import annotations

from typing import Any

from evalscope.api.benchmark import DefaultDataAdapter
from evalscope.api.dataset import Sample
from evalscope.api.metric import Score
from evalscope.api.mixin.code_execution_sandbox_mixin import CodeExecutionSandboxMixin
from .sandbox_execution import sandbox_failure_metadata

from evalscope_semi.benchmarks.code_extraction import extract_code
from evalscope_semi.benchmarks.frozen_hdl import evaluate_in_sandbox, validate_case


class FrozenSandboxAdapter(CodeExecutionSandboxMixin, DefaultDataAdapter):
    EVALUATOR = "frozen-official-harness"
    OFFICIAL_REVISION = ""
    EXTRACT_MODE = "code"
    TIMEOUT = 240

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
        prompt = str(record["input"]["prompt"])
        system_prompt = record["input"].get("system_prompt")
        if isinstance(system_prompt, str) and system_prompt:
            prompt = system_prompt.rstrip() + "\n\n" + prompt
        return Sample(
            input=prompt,
            target="",
            subset_key=str(record["subset"]),
            metadata={"case_id": case_id, **record.get("metadata", {})},
        )

    def extract_answer(self, prediction: str, task_state: Any) -> str:
        del task_state
        return extract_code(prediction, self.EXTRACT_MODE)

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
            score.explanation = "Frozen evaluator case payload was not loaded"
            score.metadata = {"failure": "MissingCasePayload"}
            return score
        try:
            passed, details = evaluate_in_sandbox(
                self, filtered_prediction, case, timeout=self.TIMEOUT
            )
            score.value = {"acc": bool(passed), "pass@1": bool(passed)}
            score.explanation = f"{self.EVALUATOR}: {'Passed' if passed else 'Failed'}"
            score.metadata = {
                "execution_method": "remote_sandbox",
                "evaluator": self.EVALUATOR,
                "official_revision": self.OFFICIAL_REVISION,
                **details,
            }
        except Exception as error:
            score.value = {"acc": False, "pass@1": False}
            score.explanation = f"Evaluator infrastructure failed: {error}"
            score.metadata = sandbox_failure_metadata(error)
        return score
