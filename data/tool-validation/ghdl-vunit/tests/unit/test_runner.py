from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ghdl_vunit_workload.runner import InputError, execute, load_plan, resolve_source, run_case


def write_plan(path: Path, files: list[str] | None = None) -> None:
    path.write_text(
        json.dumps(
            {
                "schema": "zhiman.eval/ghdl-compile-run/1.0",
                "benchmark": "ghdl-compile",
                "cases": [{"caseId": "example", "files": files or ["tb.vhd"]}],
            }
        ),
        encoding="utf-8",
    )


def test_execute_writes_compile_only_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "tb.vhd").write_text("entity tb is end; architecture a of tb is begin end;\n")
    plan = tmp_path / "run.json"
    write_plan(plan)

    def successful_run(command: list[str], **_: object) -> SimpleNamespace:
        assert "--xunit-xml" not in command
        return SimpleNamespace(returncode=0, stdout="compile passes\n")

    monkeypatch.setattr("ghdl_vunit_workload.runner.subprocess.run", successful_run)
    output = tmp_path / "workspace/output"
    summary = execute(plan, dataset, output)

    assert summary["outcome"] == "PASS"
    case = json.loads((output / "case-results.jsonl").read_text(encoding="utf-8"))
    assert case["status"] == "PASSED"
    assert case["validation_level"] == "compile_execution"
    assert case["semantic_validation"] == "not_performed"
    assert (output / case["artifacts"]["log"]).is_file()
    assert (output.parent / "status/completed.marker").is_file()


def test_explicit_vunit_mode_runs_submitted_tests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "tb.vhd").write_text("entity tb is end; architecture a of tb is begin end;\n")

    def successful_run(command: list[str], **_: object) -> SimpleNamespace:
        assert "--run-tests" in command
        report = Path(command[command.index("--xunit-xml") + 1])
        report.write_text(
            '<testsuite tests="1" failures="0"><testcase name="passes"/></testsuite>\n'
        )
        return SimpleNamespace(returncode=0, stdout="test passes\n")

    monkeypatch.setattr("ghdl_vunit_workload.runner.subprocess.run", successful_run)
    native = tmp_path / "output/native"
    result = run_case(
        {"caseId": "tests", "files": ["tb.vhd"]},
        0,
        dataset,
        native,
        timeout=30,
        run_tests=True,
    )
    assert result["status"] == "PASSED"
    assert result["validation_level"] == "submitted_tests"
    assert result["raw"]["tests"] == 1
    assert (tmp_path / "output/native/case-000000/xunit.xml").is_file()


def test_failed_vunit_case_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "broken.vhd").write_text("not vhdl\n", encoding="utf-8")
    plan = tmp_path / "run.json"
    write_plan(plan, ["broken.vhd"])
    monkeypatch.setattr(
        "ghdl_vunit_workload.runner.subprocess.run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout="syntax error\n"),
    )
    output = tmp_path / "workspace/output"
    summary = execute(plan, dataset, output)
    assert summary["outcome"] == "FAIL"
    case = json.loads((output / "case-results.jsonl").read_text(encoding="utf-8"))
    assert case["status"] == "FAILED"
    assert case["raw"]["exitCode"] == 1
    assert case["failure"]["category"] == "code_error"
    assert "GHDL compilation exited" in case["error"]
    assert "syntax error" in (output / case["artifacts"]["log"]).read_text(encoding="utf-8")


def test_timeout_is_a_failed_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "tb.vhd").write_text("entity tb is end; architecture a of tb is begin end;\n")
    plan = tmp_path / "run.json"
    write_plan(plan)

    def timeout(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired("vunit", 1, output="partial output\n")

    monkeypatch.setattr("ghdl_vunit_workload.runner.subprocess.run", timeout)
    output = tmp_path / "workspace/output"
    summary = execute(plan, dataset, output)
    assert summary["outcome"] == "FAIL"
    case = json.loads((output / "case-results.jsonl").read_text(encoding="utf-8"))
    assert case["raw"]["exitCode"] == 124
    assert case["failure"]["category"] == "timeout"


def test_source_cannot_escape_dataset(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    outside = tmp_path / "outside.vhd"
    outside.write_text("entity outside is end;\n", encoding="utf-8")
    with pytest.raises(InputError, match="escapes"):
        resolve_source(dataset, "../outside.vhd")


def test_non_vhdl_source_is_rejected(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    source = dataset / "run.py"
    source.write_text("raise SystemExit('must not execute')\n", encoding="utf-8")
    with pytest.raises(InputError, match="must end"):
        resolve_source(dataset, "run.py")


def test_duplicate_sources_are_rejected(tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "tb.vhd").write_text("entity tb is end;\n", encoding="utf-8")
    plan = tmp_path / "run.json"
    write_plan(plan, ["tb.vhd", "tb.vhd"])
    with pytest.raises(InputError, match="duplicates"):
        execute(plan, dataset, tmp_path / "output")


def test_unsupported_plan_schema_is_rejected(tmp_path: Path) -> None:
    plan = tmp_path / "run.json"
    plan.write_text('{"schema":"wrong","benchmark":"ghdl-vunit-tests","cases":[]}')
    with pytest.raises(InputError, match="unsupported run schema"):
        load_plan(plan)
