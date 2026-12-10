"""Score a frozen NetlistBench record against a model answer."""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from evalscope_semi.third_party.netlistbench import eval_equivalence_label
from evalscope_semi.third_party.netlistbench import eval_ir_match
from evalscope_semi.third_party.netlistbench import eval_recognition


def evaluate_case(record: dict[str, Any], prediction: str) -> tuple[bool, dict[str, Any]]:
    kind = record["kind"]
    if kind == "judgment":
        expected = record["case"]["judgment_label"]["expected_answer"]
        actual, diagnostics = eval_equivalence_label.normalize_answer(prediction)
        return actual == expected, {"verdict": actual, "diagnostics": diagnostics}
    if kind == "recognition":
        case = record["case"]
        parsed, format_error = eval_recognition.parse_response(prediction)
        if parsed is None:
            return False, {"verdict": format_error or "format_error"}
        verdict, detail = eval_recognition.EVAL_FNS[case["task"]](
            case["expected"], parsed, record.get("ir"), case.get("target")
        )
        return verdict == "pass", {"verdict": verdict, "detail": detail}
    with tempfile.TemporaryDirectory(prefix="netlistbench-") as value:
        root = Path(value)
        case_path = root / "case.json"
        output_path = root / "candidate.sp"
        (root / "expected.sp").write_text(record["expected"], encoding="utf-8")
        case = json.loads(json.dumps(record["case"]))
        case["expected_artifact"]["path"] = str(root / "expected.sp")
        case_path.write_text(json.dumps(case), encoding="utf-8")
        output_path.write_text(prediction, encoding="utf-8")
        result = eval_ir_match.evaluate(case_path, output_path, "spice", "spice")
        return bool(result["pass"]), {
            "syntax_pass": result["syntax_pass"],
            "structural_pass": result["structural_pass"],
            "diagnostics": result["diagnostics"][-5:],
        }
