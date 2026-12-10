"""Unit tests for the Verilator workload runner (stub verilator in PATH)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from verilator_workload.runner import (  # noqa: E402
    InputError,
    execute,
    load_plan,
    resolve_source,
    run_commands_case,
    run_hdl_case,
    validate_commands,
)

COUNTER_SV = """module counter (input wire clk, input wire rst_n, output reg [3:0] count);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) count <= 4'd0; else count <= count + 4'd1;
endmodule
"""
TB_SV = """module tb_counter;
  reg clk = 0; reg rst_n = 0; wire [3:0] count;
  counter dut (.clk(clk), .rst_n(rst_n), .count(count));
  always #5 clk = ~clk;
  initial begin
    repeat (3) @(posedge clk);
    rst_n = 1;
    repeat (10) @(posedge clk);
    if (count == 4'd10) begin $display("TEST PASSED"); $finish; end
    else $fatal(1, "mismatch");
  end
endmodule
"""


@pytest.fixture()
def fake_verilator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """PATH stub: lint fails on bad.sv; --binary emits obj_dir/V<top> that exits 0."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "verilator"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        'args="$*"\n'
        'if [[ "$args" == *--lint-only* ]]; then\n'
        '  if [[ "$args" == *bad.sv* ]]; then echo "Error: bad syntax" >&2; exit 1; fi\n'
        "  exit 0\n"
        "fi\n"
        'if [[ "$args" == *--binary* ]]; then\n'
        '  if [[ "$args" == *bad.sv* ]]; then echo "Error: compile failed" >&2; exit 1; fi\n'
        '  top=$(echo "$args" | grep -oE -- \'--top-module [A-Za-z_][A-Za-z0-9_]*\' | awk \'{print $2}\')\n'
        "  mkdir -p obj_dir\n"
        '  printf \'#!/usr/bin/env bash\\necho "TEST PASSED"\\nexit 0\\n\' > "obj_dir/V$top"\n'
        "  chmod +x obj_dir/V$top\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return bindir


def make_dataset(tmp_path: Path) -> Path:
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "counter.sv").write_text(COUNTER_SV, encoding="utf-8")
    (dataset / "tb_counter.sv").write_text(TB_SV, encoding="utf-8")
    (dataset / "bad.sv").write_text("module bad; endmodule\n", encoding="utf-8")
    return dataset


def test_load_plan_valid(tmp_path: Path) -> None:
    plan = tmp_path / "run.json"
    plan.write_text(json.dumps({
        "schema": "zhiman.eval/verilator-run/1.0",
        "benchmark": "verilator-verification",
        "cases": [{"caseId": "c1", "source": "counter.sv"}],
    }), encoding="utf-8")
    assert load_plan(plan)["cases"][0]["caseId"] == "c1"


def test_load_plan_rejects_bad_schema(tmp_path: Path) -> None:
    plan = tmp_path / "run.json"
    plan.write_text(json.dumps({"schema": "other", "benchmark": "x", "cases": []}), encoding="utf-8")
    with pytest.raises(InputError):
        load_plan(plan)


def test_load_plan_rejects_empty_cases(tmp_path: Path) -> None:
    plan = tmp_path / "run.json"
    plan.write_text(json.dumps({
        "schema": "zhiman.eval/verilator-run/1.0",
        "benchmark": "verilator-verification",
        "cases": [],
    }), encoding="utf-8")
    with pytest.raises(InputError):
        load_plan(plan)


def test_resolve_source_rejects_escape(tmp_path: Path) -> None:
    dataset = make_dataset(tmp_path)
    with pytest.raises(InputError):
        resolve_source(dataset, "../outside.sv")


def test_resolve_source_rejects_unsupported(tmp_path: Path) -> None:
    dataset = make_dataset(tmp_path)
    with pytest.raises(InputError):
        resolve_source(dataset, "counter.txt")


def test_validate_commands_whitelist() -> None:
    assert validate_commands(["verilator --lint-only counter.sv"]) == ["verilator --lint-only counter.sv"]
    with pytest.raises(InputError):
        validate_commands(["make -C obj_dir"])
    with pytest.raises(InputError):
        validate_commands(["verilator --binary counter.sv; rm -rf /"])
    with pytest.raises(InputError):
        validate_commands(["verilator --binary counter.sv $(pwd)"])


def test_run_hdl_case_pass(tmp_path: Path, fake_verilator: Path) -> None:
    dataset = make_dataset(tmp_path)
    native = tmp_path / "native"
    result = run_hdl_case(
        {"caseId": "c1", "source": "counter.sv", "tb": "tb_counter.sv"},
        0, dataset, native, timeout=30)
    assert result["status"] == "PASSED"
    assert result["lint_rc"] == 0 and result["build_rc"] == 0 and result["sim_rc"] == 0
    assert result["semantic_validation"] == "submitted_tests"
    assert (native / "case-000000" / "lint.log").is_file()
    assert (native / "case-000000" / "build.log").is_file()
    assert (native / "case-000000" / "sim.log").is_file()
    assert (native / "case-000000" / "lint.log").read_text().startswith("$ verilator ")


def test_run_hdl_case_without_explicit_tb_stops_after_compile(
    tmp_path: Path, fake_verilator: Path
) -> None:
    dataset = make_dataset(tmp_path)
    native = tmp_path / "native"
    result = run_hdl_case(
        {"caseId": "compile", "files": ["counter.sv", "tb_counter.sv"]},
        0, dataset, native, timeout=30,
    )
    assert result["status"] == "PASSED"
    assert result["sim_rc"] is None
    assert result["validation_level"] == "compile_execution"
    assert result["semantic_validation"] == "not_performed"
    assert not (native / "case-000000" / "sim.log").exists()


def test_run_hdl_case_lint_fail(tmp_path: Path, fake_verilator: Path) -> None:
    dataset = make_dataset(tmp_path)
    native = tmp_path / "native"
    result = run_hdl_case({"caseId": "bad", "source": "bad.sv"}, 0, dataset, native, timeout=30)
    assert result["status"] == "FAILED"
    assert result["error"] == "lint failed"
    assert result["failure"]["category"] == "code_error"


def test_run_commands_case_pass(tmp_path: Path, fake_verilator: Path) -> None:
    dataset = make_dataset(tmp_path)
    native = tmp_path / "native"
    result = run_commands_case(
        {"caseId": "cmds", "commands": [
            "verilator --lint-only --timing counter.sv tb_counter.sv",
            "verilator --binary --timing --top-module tb_counter counter.sv tb_counter.sv",
        ]},
        0, dataset, native, timeout=30)
    assert result["status"] == "PASSED"
    assert (native / "case-000000" / "cmd-1.log").is_file()
    assert (native / "case-000000" / "cmd-2.log").is_file()
    assert (native / "case-000000" / "cmd-1.log").read_text().startswith("$ verilator ")


def test_run_commands_case_fail_at_second(tmp_path: Path, fake_verilator: Path) -> None:
    dataset = make_dataset(tmp_path)
    native = tmp_path / "native"
    result = run_commands_case(
        {"caseId": "cmds", "commands": [
            "verilator --lint-only counter.sv",
            "verilator --binary --top-module bad bad.sv",
        ]},
        0, dataset, native, timeout=30)
    assert result["status"] == "FAILED"
    assert result["fail_index"] == 2


def test_execute_summary(tmp_path: Path, fake_verilator: Path) -> None:
    dataset = make_dataset(tmp_path)
    plan = tmp_path / "run.json"
    plan.write_text(json.dumps({
        "schema": "zhiman.eval/verilator-run/1.0",
        "benchmark": "verilator-verification",
        "cases": [
            {"caseId": "good", "source": "counter.sv", "tb": "tb_counter.sv"},
            {"caseId": "bad", "source": "bad.sv"},
        ],
    }), encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    summary = execute(plan, dataset, output)
    assert summary["outcome"] == "FAIL"
    assert summary["summary"]["passed"] == 1
    assert summary["summary"]["failed"] == 1
    workload_result = json.loads((output / "workload-result.json").read_text(encoding="utf-8"))
    assert workload_result["outcome"] == "FAIL"
