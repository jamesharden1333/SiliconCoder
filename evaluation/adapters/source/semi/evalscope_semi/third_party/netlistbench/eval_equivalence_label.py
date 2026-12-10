#!/usr/bin/env python3

import argparse
import json
import re
from pathlib import Path


YES_PATTERN = re.compile(r"\byes\b", re.IGNORECASE)
NO_PATTERN = re.compile(r"\bno\b", re.IGNORECASE)


def load_case(case_path: Path) -> dict:
    with case_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_output_text(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def normalize_answer(text: str) -> tuple[str | None, list[dict]]:
    diagnostics: list[dict] = []
    lowered = text.strip().lower()
    if lowered in {"yes", "no"}:
        return lowered, diagnostics

    yes_match = YES_PATTERN.search(text)
    no_match = NO_PATTERN.search(text)
    if yes_match and no_match:
        diagnostics.append(
            {
                "code": "AMBIGUOUS_OUTPUT",
                "layer": "syntax",
                "message": "Output contains both yes and no.",
                "severity": "error",
                "details": {"raw_output": text},
            }
        )
        return None, diagnostics
    if yes_match:
        diagnostics.append(
            {
                "code": "NON_CANONICAL_OUTPUT",
                "layer": "oracle",
                "message": "Output contains yes but not as a canonical single-token answer.",
                "severity": "warning",
                "details": {"raw_output": text},
            }
        )
        return "yes", diagnostics
    if no_match:
        diagnostics.append(
            {
                "code": "NON_CANONICAL_OUTPUT",
                "layer": "oracle",
                "message": "Output contains no but not as a canonical single-token answer.",
                "severity": "warning",
                "details": {"raw_output": text},
            }
        )
        return "no", diagnostics

    diagnostics.append(
        {
            "code": "ANSWER_NOT_FOUND",
            "layer": "syntax",
            "message": "Could not extract a yes/no answer from model output.",
            "severity": "error",
            "details": {"raw_output": text},
        }
    )
    return None, diagnostics


def evaluate(case_path: Path, output_path: Path) -> dict:
    case = load_case(case_path)
    label = case.get("judgment_label")
    if not label:
        raise RuntimeError("Case does not define judgment_label.")

    raw_output = load_output_text(output_path)
    normalized_answer, diagnostics = normalize_answer(raw_output)
    syntax_pass = normalized_answer is not None
    structural_pass = syntax_pass and normalized_answer == label["expected_answer"]
    locality_pass = structural_pass

    if syntax_pass and not structural_pass:
        diagnostics.append(
            {
                "code": "LABEL_MISMATCH",
                "layer": "structural",
                "message": "Model answer does not match the expected equivalence label.",
                "severity": "error",
                "details": {
                    "expected_answer": label["expected_answer"],
                    "actual_answer": normalized_answer,
                    "equivalent": label["equivalent"],
                },
            }
        )

    return {
        "case_id": case["case_id"],
        "oracle_id": "oracle.equivalence_label",
        "oracle_version": "0.1.0",
        "syntax_pass": syntax_pass,
        "structural_pass": structural_pass,
        "behavioral_pass": None,
        "locality_pass": locality_pass,
        "diagnostics": diagnostics,
        "normalization_trace": [
            {
                "name": "load_output_text",
                "applied": True,
                "details": {"path": str(output_path)},
            },
            {
                "name": "normalize_yes_no_answer",
                "applied": True,
                "details": {"normalized_answer": normalized_answer},
            },
            {
                "name": "compare_label",
                "applied": syntax_pass,
                "details": {"expected_answer": label["expected_answer"]},
            },
        ],
        "pass": structural_pass,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate yes/no outputs for equivalence_judgment cases.")
    parser.add_argument("case", help="Path to case.json")
    parser.add_argument("output", help="Path to model output text file")
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    args = parser.parse_args()

    result = evaluate(Path(args.case), Path(args.output))
    if args.pretty:
        print(json.dumps(result, indent=2))
    else:
        print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
