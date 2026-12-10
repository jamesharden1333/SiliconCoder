from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from evalscope.api.benchmark import BenchmarkMeta, DefaultDataAdapter
from evalscope.api.dataset import Sample
from evalscope.api.metric import Score
from evalscope.api.registry import register_benchmark

from evalscope_semi.benchmarks.netlist_oracle import evaluate_case


REVISION = "413c56f4fedd2c574d4be0ffcc66480504f8d364"
SUBSETS = [
    "basic_compound_edit_sequence_12step", "basic_compound_edit_sequence_15step",
    "basic_compound_edit_sequence_3step", "basic_compound_edit_sequence_6step",
    "basic_compound_edit_sequence_9step", "connectivity_edit", "device_add",
    "device_remove", "device_replace", "parameter_edit", "rename_propagation",
    "subckt_inline_expand", "subckt_internal_compound_3step",
    "subckt_internal_compound_6step", "subckt_internal_compound_9step",
    "subckt_port_swap", "judgment", "T1", "T2a", "T2b", "T3", "T4", "T5", "T6",
]


@register_benchmark(BenchmarkMeta(
    name="netlistbench", pretty_name="NetlistBench v2",
    description="2,342 SPICE netlist recognition and manipulation cases with the official structural oracle.",
    dataset_id=str(Path(os.environ.get("SILICONCODER_BENCHMARK_DIR", "datasets")) / "netlistbench_v2_official"), subset_list=SUBSETS,
    default_subset="device_replace", prompt_template="{question}", system_prompt="",
    few_shot_num=0, metric_list=["acc"],
    tags=["Semiconductor", "SPICE", "Netlist", "Recognition", "Editing"],
    extra_params={"generation_defaults": {"thinking": None, "maxTokens": 32768, "temperature": 0, "timeout": 1200, "retries": 1}},
))
class NetlistBenchAdapter(DefaultDataAdapter):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reformat_subset = True
        self._cases: dict[str, dict[str, Any]] = {}

    def load_from_disk(self, use_local_loader: bool = False):
        return super().load_from_disk(use_local_loader=True)

    def record_to_sample(self, record: dict[str, Any]) -> Sample:
        case_id = str(record.get("id", ""))
        kind = str(record.get("kind", ""))
        if not case_id or kind not in {"edit", "judgment", "recognition"}:
            raise ValueError("invalid frozen NetlistBench row")
        self._cases[case_id] = record
        return Sample(
            input=str(record["input"]["prompt"]), target="",
            subset_key=str(record["subset"]), metadata={"case_id": case_id, "kind": kind},
        )

    def extract_answer(self, prediction: str, task_state: Any) -> str:
        del task_state
        return prediction.strip()

    _evaluate = staticmethod(evaluate_case)

    def match_score(self, original_prediction: str, filtered_prediction: str, reference: str, task_state: Any) -> Score:
        del reference
        case_id = str((task_state.metadata or {}).get("case_id", ""))
        score = Score(prediction=original_prediction, extracted_prediction=filtered_prediction, main_score_name="acc")
        record = self._cases.get(case_id)
        if record is None:
            score.value = {"acc": False}
            score.explanation = "NetlistBench case payload was not loaded"
            score.metadata = {"failure": "MissingCasePayload"}
            return score
        try:
            passed, details = self._evaluate(record, filtered_prediction)
            score.value = {"acc": bool(passed)}
            score.explanation = f"Official NetlistBench v2 oracle: {'Passed' if passed else 'Failed'}"
            score.metadata = {"evaluator": "netlistbench-v2-official", "official_revision": REVISION, **details}
        except Exception as error:
            score.value = {"acc": False}
            score.explanation = f"NetlistBench evaluator infrastructure failed: {error}"
            score.metadata = {"failure": type(error).__name__, "failure_class": "infrastructure_error"}
        return score
