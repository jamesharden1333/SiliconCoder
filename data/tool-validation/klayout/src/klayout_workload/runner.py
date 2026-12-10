from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

SUPPORTED = {".gds", ".gds2", ".oas", ".oasis", ".cif"}


class InputError(ValueError):
    pass


def inspect_layout(source: Path, output: Path) -> dict:
    if source.suffix.lower() not in SUPPORTED:
        raise InputError("supported layout formats are GDS, OASIS, and CIF")
    if not source.is_file() or source.stat().st_size == 0:
        raise InputError("layout must be a non-empty regular file")
    if source.stat().st_size > 256 * 1024 * 1024:
        raise InputError("layout exceeds the 256 MiB limit")
    import klayout.db as kdb

    layout = kdb.Layout()
    try:
        layout.read(str(source))
    except Exception as error:
        raise InputError(f"KLayout could not read the layout: {error}") from error
    tops = list(layout.top_cells())
    if not tops:
        raise InputError("layout has no top cells")
    shape_count = sum(cell.shapes(layer).size() for cell in layout.each_cell() for layer in layout.layer_indexes())
    if shape_count < 1:
        raise InputError("layout contains no geometry")
    output.parent.mkdir(parents=True, exist_ok=True)
    layout.write(str(output))
    check = kdb.Layout()
    check.read(str(output))
    if not list(check.top_cells()) or output.stat().st_size == 0:
        raise RuntimeError("normalized GDS failed downstream read-back")
    return {
        "schema": "zhiman.eval/klayout-report/1.0",
        "status": "passed",
        "sourceSha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "databaseUnit": layout.dbu,
        "cells": layout.cells(),
        "topCells": sorted(cell.name for cell in tops),
        "layers": len(list(layout.layer_indexes())),
        "shapes": shape_count,
        "artifact": "normalized.gds",
    }


def execute(source: Path, output_root: Path) -> dict:
    started = time.monotonic()
    output_root.mkdir(parents=True, exist_ok=True)
    artifact = output_root / "normalized.gds"
    report = inspect_layout(source, artifact)
    (output_root / "layout-report.json").write_text(json.dumps(report, indent=2) + "\n")
    result = {"schema":"zhiman.eval/klayout-workload-result/1.0","phase":"SUCCEEDED","outcome":"PASS","benchmark":"klayout-layout-validation","dataset":"ic-layout-files","summary":{"total":1,"passed":1,"failed":0},"durationMs":round((time.monotonic()-started)*1000),"caseResults":"layout-report.json"}
    (output_root / "workload-result.json").write_text(json.dumps(result, indent=2) + "\n")
    return result
