"""Frozen contract for KLayout runset-bound Coding SFT.

The Harbor runner executes exactly one script file (DRC deck, LVS deck, Ruby
script, or pya macro) headlessly with `klayout -b -r <runset> <fixture>`,
where the fixture is a fixed OASIS layout owned by the harness. A run passes
when klayout exits 0: the deck parses, every DSL/pya call resolves, and the
script runs to completion against real layout data. Students never write
layout files; layouts are validator-side inputs. Like yosys_contract, this
module is planning-side only: the Adapter never imports it.
"""
from __future__ import annotations

import re
from typing import Any

KLAYOUT_RUNSET_RESULT_SCHEMA = "zhiman.eval/klayout-runset-workload-result/1.0"
KLAYOUT_RUNSET_REPORT_SCHEMA = "zhiman.eval/klayout-runset-report/1.0"

# Mirrors klayout_runset_workload.runner.SUPPORTED; DRC decks dominate.
ACCEPTED_SUFFIXES = (".drc", ".lvs", ".rb", ".py", ".lym")
STUDENT_SUFFIXES = ACCEPTED_SUFFIXES
MAX_RUNSET_BYTES = 8 * 1024 * 1024

KLAYOUT_EXEC_CONTRACT: dict[str, Any] = {
    "software": "KLayout",
    "workload_version": "0.30.10",
    "validator": "klayout-runset",
    "benchmark": "klayout-runset-execution",
    "answer_files": ["answer.drc"],
    "source": "answer.drc",
    "oracle_scope": "execution_only",
    "notes": [
        "Student writes one runset/macro script (DRC deck, LVS deck, Ruby, or pya).",
        "Runner executes it headlessly via klayout -b -r against a fixed fixture "
        "layout (input.oas) with the output directory as working directory.",
        "execution_valid means klayout exits 0 (parse + API resolution + completion).",
        "This execution-only gate does not judge DRC/LVS rule semantics, marker counts, "
        "geometry counts, or the correctness of produced layout results.",
    ],
}

_PLACEHOLDER_RE = re.compile(r"\b(TODO|FIXME|XXX|placeholder|\.\.\. <)\b")
_RUBY_EXT = (".drc", ".lvs", ".rb", ".lym")


def source_name(sample: dict[str, Any]) -> str:
    files = sample.get("answer_files") or sample.get("required_answer_files") or []
    runsets = [name for name in files if str(name).lower().endswith(ACCEPTED_SUFFIXES)]
    if len(runsets) != 1:
        raise ValueError(
            f"{sample.get('sample_id')}: KLayout execution needs exactly one runset "
            f"file in {ACCEPTED_SUFFIXES}, got {files}"
        )
    return str(runsets[0])


def layout_errors(filename: str, content: str) -> list[str]:
    """Static pre-checks for student-written runset text.

    The real verdict always comes from the headless execution; these checks
    only catch degenerate answers before shipping them to the runner.
    """
    errors: list[str] = []
    if not filename.lower().endswith(STUDENT_SUFFIXES):
        return errors
    text = content or ""
    if not text.strip():
        errors.append(f"{filename} is empty")
        return errors
    if len(text.encode("utf-8")) > MAX_RUNSET_BYTES:
        errors.append(f"{filename} exceeds the 8 MiB runset limit")
    if _PLACEHOLDER_RE.search(text):
        errors.append(f"{filename} contains placeholder markers (TODO/FIXME/...)")
    if filename.lower().endswith(_RUBY_EXT):
        if text.count('"') % 2 or text.count("'") % 2:
            errors.append(f"{filename} has unbalanced string quotes")
        if not re.search(r"\b(end|output|puts|report|source|import|input)\b", text):
            errors.append(f"{filename} has no recognizable DSL/pya statement")
    return errors
