"""Frozen contract for Yosys execution-bound Coding SFT.

The Harbor runner synthesizes one .v/.sv file. It does not run a student .ys
script. Later Question Writer must freeze filename + top module; no fixture
overlay is required.
"""
from __future__ import annotations

import re
from typing import Any

YOSYS_RUN_SCHEMA = "zhiman.eval/yosys-run/1.0"
TOP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
FORBIDDEN_IN_RTL = (
    "testbench",
    "$dumpfile",
    "$dumpvars",
    "$finish",
    "$stop",
    "initial begin",
)

YOSYS_EXEC_CONTRACT: dict[str, Any] = {
    "software": "Yosys",
    "workload_version": "0.67",
    "validator": "yosys",
    "benchmark": "yosys-synthesis",
    "answer_files": ["answer.sv"],
    "source": "answer.sv",
    "frontend": "read_slang",
    "notes": [
        "Student writes one synthesizable RTL file.",
        "Runner runs: read_slang; hierarchy -check -top <top>; synth -top <top>; check -assert; write_verilog netlist.v",
        "execution_valid means yosys rc=0 and netlist.v is non-empty.",
        "This does not prove functional correctness.",
    ],
}


def run_plan(sample_id: str, source: str, top: str) -> dict[str, Any]:
    if not TOP_RE.fullmatch(top):
        raise ValueError(f"invalid Yosys top module: {top!r}")
    if not source.endswith((".v", ".sv")):
        raise ValueError(f"Yosys source must be .v or .sv: {source}")
    return {
        "schema": YOSYS_RUN_SCHEMA,
        "benchmark": "yosys-synthesis",
        "cases": [{"caseId": f"{sample_id}-synth", "source": source, "top": top}],
    }


def extract_top(sample: dict[str, Any]) -> str:
    contract = sample.get("contract") or {}
    if isinstance(contract, dict):
        top = contract.get("top") or (contract.get("preserved_names") or {}).get("top")
        if top:
            return str(top)
    names = sample.get("preserved_names") or {}
    if isinstance(names, dict) and names.get("top"):
        return str(names["top"])
    raise ValueError(f"{sample.get('sample_id')}: missing frozen top module")


def source_name(sample: dict[str, Any]) -> str:
    files = sample.get("answer_files") or sample.get("required_answer_files") or ["answer.sv"]
    rtl = [name for name in files if str(name).endswith((".v", ".sv"))]
    if len(rtl) != 1:
        raise ValueError(f"{sample.get('sample_id')}: Yosys execution needs exactly one .v/.sv, got {files}")
    return str(rtl[0])


def rtl_errors(filename: str, content: str, top: str) -> list[str]:
    errors: list[str] = []
    text = content or ""
    lowered = text.lower()
    if not text.strip():
        errors.append(f"{filename} is empty")
        return errors
    if not re.search(rf"\bmodule\s+{re.escape(top)}\b", text):
        errors.append(f"{filename} missing module {top}")
    for token in FORBIDDEN_IN_RTL:
        if token in lowered:
            errors.append(f"{filename} contains forbidden token: {token}")
    return errors
