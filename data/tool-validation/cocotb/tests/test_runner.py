from __future__ import annotations

import json
from pathlib import Path

import pytest

from cocotb_workload.register import registration_payload
from cocotb_workload.runner import InputError, load_project


def write_project(root: Path, **updates: object) -> None:
    data = {
        "schema": "zhiman.eval/cocotb-project/1.0",
        "top": "dut",
        "language": "verilog",
        "sources": ["dut.v"],
        "testModules": ["test_dut"],
    }
    data.update(updates)
    (root / "project.json").write_text(json.dumps(data))
    (root / "dut.v").write_text("module dut; endmodule\n")
    (root / "test_dut.py").write_text("# test\n")


def test_load_project_accepts_fixed_plan(tmp_path: Path) -> None:
    write_project(tmp_path)
    assert load_project(tmp_path)["top"] == "dut"


@pytest.mark.parametrize("top", ["", "bad-top", "a;b"])
def test_rejects_unsafe_top(tmp_path: Path, top: str) -> None:
    write_project(tmp_path, top=top)
    with pytest.raises(InputError, match="top"):
        load_project(tmp_path)


def test_rejects_path_escape(tmp_path: Path) -> None:
    write_project(tmp_path, sources=["../dut.v"])
    with pytest.raises(InputError, match="escapes"):
        load_project(tmp_path)


def test_registration_requires_digest() -> None:
    digest = "sha256:" + "a" * 64
    assert registration_payload("harbor/evaluation/cocotb", digest, {})["digest"] == digest
    with pytest.raises(ValueError, match="digest"):
        registration_payload("harbor/evaluation/cocotb", "latest", {})
