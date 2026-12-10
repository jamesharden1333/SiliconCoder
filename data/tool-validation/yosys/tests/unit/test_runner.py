from __future__ import annotations

import json
from pathlib import Path

import pytest

from yosys_workload.runner import InputError, execute, resolve_source


def write_plan(path: Path, source: str = "counter.v", top: str | None = "counter") -> None:
    case: dict[str, str] = {"caseId": "counter", "source": source}
    if top is not None:
        case["top"] = top
    path.write_text(
        json.dumps(
            {
                "schema": "zhiman.eval/yosys-run/1.0",
                "benchmark": "yosys-synthesis",
                "cases": [case],
            }
        ),
        encoding="utf-8",
    )


def test_execute_writes_standard_results(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "counter.v").write_text("module counter; endmodule\n", encoding="utf-8")
    plan = tmp_path / "run.json"
    write_plan(plan)
    output = tmp_path / "workspace" / "output"

    def fake_run(command: list[str], **_: object):
        script = command[-1]
        netlist = Path(script.rsplit("write_verilog -noattr ", 1)[1])
        netlist.write_text("module counter; endmodule\n", encoding="utf-8")
        return type("Completed", (), {"returncode": 0, "stdout": "Yosys success\n"})()

    monkeypatch.setattr("yosys_workload.runner.subprocess.run", fake_run)
    summary = execute(plan, dataset, output)

    assert summary["outcome"] == "PASS"
    case = json.loads((output / "case-results.jsonl").read_text(encoding="utf-8"))
    assert case["status"] == "PASSED"
    assert case["raw"]["frontend"] == "read_verilog"
    assert (output / case["artifacts"]["netlist"]).is_file()
    assert (output.parent / "status/completed.marker").is_file()


def test_source_must_stay_inside_dataset(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (tmp_path / "outside.v").write_text("module outside; endmodule\n", encoding="utf-8")
    with pytest.raises(InputError, match="escapes"):
        resolve_source(dataset, "../outside.v")


def test_execute_without_top_synthesizes_file_scope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "design.v").write_text("module design; endmodule\n", encoding="utf-8")
    plan = tmp_path / "run.json"
    write_plan(plan, source="design.v", top=None)
    output = tmp_path / "workspace" / "output"
    observed_script = ""

    def fake_run(command: list[str], **_: object):
        nonlocal observed_script
        observed_script = command[-1]
        netlist = Path(observed_script.rsplit("write_verilog -noattr ", 1)[1])
        netlist.write_text("module design; endmodule\n", encoding="utf-8")
        return type("Completed", (), {"returncode": 0, "stdout": "Yosys success\n"})()

    monkeypatch.setattr("yosys_workload.runner.subprocess.run", fake_run)
    summary = execute(plan, dataset, output)

    assert summary["outcome"] == "PASS"
    assert "hierarchy -check; synth;" in observed_script
    assert "-top" not in observed_script
    result = json.loads((output / "case-results.jsonl").read_text(encoding="utf-8"))
    assert result["raw"]["scope"] == "file"
    assert result["raw"]["top"] is None


def test_case_must_be_an_object(tmp_path: Path) -> None:
    plan = tmp_path / "run.json"
    plan.write_text(
        json.dumps(
            {
                "schema": "zhiman.eval/yosys-run/1.0",
                "benchmark": "yosys-synthesis",
                "cases": ["not-an-object"],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(InputError, match="must be an object"):
        execute(plan, tmp_path, tmp_path / "output")


@pytest.mark.parametrize("top", ["", "9bad", "bad-name", "top; delete"])
def test_invalid_top_is_rejected(tmp_path: Path, top: str) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "counter.v").write_text("module counter; endmodule\n", encoding="utf-8")
    plan = tmp_path / "run.json"
    write_plan(plan, top=top)
    with pytest.raises(InputError, match="invalid top"):
        execute(plan, dataset, tmp_path / "output")
