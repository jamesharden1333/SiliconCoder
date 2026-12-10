"""Score frozen NetlistBench cases and saved model predictions by case ID."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "adapters/source/semi"))
from evalscope_semi.benchmarks.netlist_oracle import evaluate_case


def load_rows(path):
    rows = {}
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
                raise ValueError(f"{path}:{number}: expected a nonempty string id")
            if row["id"] in rows:
                raise ValueError(f"{path}:{number}: duplicate id {row['id']}")
            rows[row["id"]] = row
    if not rows:
        raise ValueError(f"{path}: empty input")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--predictions", required=True, type=Path)
    args = parser.parse_args()
    cases = load_rows(args.cases)
    predictions = load_rows(args.predictions)
    if cases.keys() != predictions.keys():
        missing = len(cases.keys() - predictions.keys())
        extra = len(predictions.keys() - cases.keys())
        parser.error(f"prediction IDs differ from cases ({missing} missing, {extra} extra)")
    results = []
    for key, case in cases.items():
        if case.get("kind") not in {"judgment", "recognition", "edit"}:
            parser.error(f"{key}: unknown case kind")
        answer = predictions[key].get("prediction")
        if not isinstance(answer, str):
            parser.error(f"{key}: prediction must be a string")
        passed, detail = evaluate_case(case, answer.strip())
        results.append({"id": key, "passed": passed, "detail": detail})
    for result in results:
        print(json.dumps(result, ensure_ascii=False))
    count = sum(row["passed"] for row in results)
    print(f"{count}/{len(results)} passed ({100 * count / len(results):.2f}%)", file=sys.stderr)


if __name__ == "__main__":
    main()
