from __future__ import annotations

import json
from pathlib import Path

import pytest

from openroad_flow_workload.runner import InputError, cpu_count, execute, load_design


def write_design(root: Path, *, platform: str = "nangate45") -> None:
    root.mkdir()
    (root / "counter.v").write_text("module counter(input clk); endmodule\n", encoding="utf-8")
    (root / "constraint.sdc").write_text("current_design counter\n", encoding="utf-8")
    (root / "design.json").write_text(
        json.dumps(
            {
                "schema": "zhiman.eval/openroad-design/1.0",
                "design_name": "counter",
                "platform": platform,
                "verilog_files": ["counter.v"],
                "sdc_file": "constraint.sdc",
            }
        ),
        encoding="utf-8",
    )


def write_plan(path: Path, design: str = "counter") -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "zhiman.eval/openroad-flow-run/1.0",
                "benchmark": "openroad-rtl-to-gds",
                "cases": [{"caseId": "counter", "design": design}],
            }
        ),
        encoding="utf-8",
    )


def test_execute_writes_gds_and_standard_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_design(dataset / "counter")
    plan = tmp_path / "run.json"
    write_plan(plan)
    output = tmp_path / "workspace/output"

    class FakeStdout:
        def __iter__(self):
            return iter(["OpenROAD success\n"])

    class SuccessfulProcess:
        stdout = FakeStdout()

        def __init__(self, command: list[str], **_: object):
            work_home = Path(
                next(item.split("=", 1)[1] for item in command if item.startswith("WORK_HOME="))
            )
            gds = work_home / "results/nangate45/counter/base/6_final.gds"
            gds.parent.mkdir(parents=True)
            gds.write_bytes(b"GDSII")

        def wait(self, timeout: int | None = None) -> int:
            return 0

        def kill(self) -> None:
            raise AssertionError("successful process must not be killed")

    def fake_popen(command: list[str], **kwargs: object):
        return SuccessfulProcess(command, **kwargs)

    monkeypatch.setattr("openroad_flow_workload.runner.subprocess.Popen", fake_popen)
    summary = execute(plan, dataset, output)

    assert summary["outcome"] == "PASS"
    case = json.loads((output / "case-results.jsonl").read_text(encoding="utf-8"))
    assert case["status"] == "PASSED"
    assert (output / case["artifacts"]["gds"]).read_bytes() == b"GDSII"
    assert (output.parent / "status/completed.marker").is_file()


def test_failed_flow_is_a_failed_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_design(dataset / "counter")
    plan = tmp_path / "run.json"
    write_plan(plan)

    class FailedProcess:
        stdout = iter(["syntax error\n"])

        def wait(self, timeout: int | None = None) -> int:
            return 2

        def kill(self) -> None:
            raise AssertionError("failed process must not be killed")

    monkeypatch.setattr(
        "openroad_flow_workload.runner.subprocess.Popen", lambda *_args, **_kwargs: FailedProcess()
    )
    summary = execute(plan, dataset, tmp_path / "workspace/output")
    assert summary["outcome"] == "FAIL"


def test_cpu_count_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROAD_FLOW_CPUS", "2")
    assert cpu_count() == 2
    monkeypatch.setenv("OPENROAD_FLOW_CPUS", "8")
    with pytest.raises(InputError, match="between 1 and 4"):
        cpu_count()


def test_design_must_stay_inside_dataset(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    outside = tmp_path / "outside"
    write_design(outside)
    with pytest.raises(InputError, match="escapes the dataset directory"):
        load_design(dataset, "../outside")


def test_only_nangate45_is_accepted(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_design(dataset / "counter", platform="sky130hd")
    with pytest.raises(InputError, match="unsupported platform"):
        load_design(dataset, "counter")


def test_core_area_must_stay_inside_die(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_design(dataset / "counter")
    design_path = dataset / "counter/design.json"
    design = json.loads(design_path.read_text(encoding="utf-8"))
    design["die_area"] = [0, 0, 100, 100]
    design["core_area"] = [-1, 10, 90, 90]
    design_path.write_text(json.dumps(design), encoding="utf-8")
    with pytest.raises(InputError, match="inside die_area"):
        load_design(dataset, "counter")


@pytest.mark.parametrize("name", ["", "9counter", "bad-name", "counter;rm"])
def test_invalid_design_name_is_rejected(tmp_path: Path, name: str) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_design(dataset / "counter")
    design_path = dataset / "counter/design.json"
    design = json.loads(design_path.read_text(encoding="utf-8"))
    design["design_name"] = name
    design_path.write_text(json.dumps(design), encoding="utf-8")
    with pytest.raises(InputError, match="invalid design_name"):
        load_design(dataset, "counter")
