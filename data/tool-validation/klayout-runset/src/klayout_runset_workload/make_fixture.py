"""Generate the fixed input files used by every runset execution.

Deterministic fixtures owned by the harness (students never write these):
- input.oas: METAL1 (1/0) axis-aligned rectangle plus a 45-degree rotated
  square so angle selectors have edges to find, METAL2 (2/0) rectangle, and
  a minimal CMOS inverter drawn on ndiff/pdiff/poly/metal1 with port labels
  so LVS device extraction has plausible geometry to work on.
- schematic.cdl: the matching CMOS-inverter netlist (ports A, Y, VDD, VSS).
"""
from __future__ import annotations

from pathlib import Path

import klayout.db as kdb

SCHEMATIC_CDL = """* minimal cmos inverter matching input.oas
.SUBCKT INV A Y VDD VSS
M1 Y A VDD VDD PMOS W=1.0U L=0.1U
M2 Y A VSS VSS NMOS W=0.5U L=0.1U
.ENDS INV
"""


def add_inverter(layout: kdb.Layout, top: kdb.Cell) -> None:
    ndiff = layout.layer(3, 0)
    pdiff = layout.layer(4, 0)
    poly = layout.layer(5, 0)
    metal1 = layout.layer(6, 0)
    label_layer = layout.layer(6, 1)
    # NMOS diffusion strip crossed by poly gate at x=40
    top.shapes(ndiff).insert(kdb.DBox(38.0, 0.0, 42.0, 2.0))
    # PMOS diffusion strip crossed by the same gate
    top.shapes(pdiff).insert(kdb.DBox(38.0, 4.0, 42.0, 6.0))
    top.shapes(poly).insert(kdb.DBox(39.9, -0.5, 40.1, 6.5))
    # Input rail to both gates, output rail to both drains
    top.shapes(metal1).insert(kdb.DBox(30.0, 2.9, 44.0, 3.1))
    top.shapes(metal1).insert(kdb.DBox(41.0, 0.9, 44.0, 1.1))
    top.shapes(metal1).insert(kdb.DBox(41.0, 4.9, 44.0, 5.1))
    top.shapes(metal1).insert(kdb.DBox(43.9, 0.0, 44.1, 6.0))
    for text, x, y in (("A", 31.0, 3.0), ("Y", 44.0, 6.0), ("VDD", 36.0, 5.0), ("VSS", 36.0, 1.0)):
        top.shapes(label_layer).insert(kdb.DText(text, kdb.DTrans(kdb.DVector(x, y))))


def main() -> int:
    layout = kdb.Layout()
    layout.dbu = 0.001
    top = layout.create_cell("TOP")
    metal1 = layout.layer(1, 0)
    metal2 = layout.layer(2, 0)
    top.shapes(metal1).insert(kdb.DBox(0.0, 0.0, 10.0, 2.0))
    diamond = kdb.DPolygon(
        [kdb.DPoint(20.0, 0.0), kdb.DPoint(22.0, 2.0), kdb.DPoint(24.0, 0.0), kdb.DPoint(22.0, -2.0)]
    )
    top.shapes(metal1).insert(diamond.transformed(kdb.DCplxTrans(45)))
    top.shapes(metal2).insert(kdb.DBox(0.0, 5.0, 5.0, 7.0))
    add_inverter(layout, top)
    fixture_dir = Path("/opt/eval/fixture")
    fixture_dir.mkdir(parents=True, exist_ok=True)
    layout.write(str(fixture_dir / "input.oas"))
    (fixture_dir / "schematic.cdl").write_text(SCHEMATIC_CDL)
    check = kdb.Layout()
    check.read(str(fixture_dir / "input.oas"))
    assert list(check.top_cells()), "fixture lost its top cell on read-back"
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
