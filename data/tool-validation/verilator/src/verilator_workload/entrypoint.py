"""Container entrypoint: run / manifest / smoke / register commands."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from verilator_workload import register
from verilator_workload.runner import InputError, execute

MANIFEST_PATH = Path("/opt/eval/image-manifest.json")


def _smoke() -> int:
    """Real processing smoke test during image build: lint + binary + simulate."""
    import tempfile
    workdir = Path(tempfile.mkdtemp(prefix="verilator-smoke-"))
    counter = workdir / "counter.sv"
    counter.write_text(
        "module counter (input wire clk, input wire rst_n, output reg [3:0] count);\n"
        "  always @(posedge clk or negedge rst_n)\n"
        "    if (!rst_n) count <= 4'd0; else count <= count + 4'd1;\n"
        "endmodule\n",
        encoding="utf-8",
    )
    testbench = workdir / "tb_counter.sv"
    testbench.write_text(
        "module tb_counter;\n"
        "  reg clk = 0; reg rst_n = 0; wire [3:0] count;\n"
        "  counter dut (.clk(clk), .rst_n(rst_n), .count(count));\n"
        "  always #5 clk = ~clk;\n"
        "  initial begin\n"
        "    repeat (3) @(posedge clk);\n"
        "    rst_n = 1;\n"
        "    repeat (10) @(posedge clk);\n"
        "    if (count == 4'd10) begin $display(\"TEST PASSED\"); $finish; end\n"
        "    else begin $display(\"TEST FAILED\"); $fatal(1, \"mismatch\"); end\n"
        "  end\n"
        "endmodule\n",
        encoding="utf-8",
    )
    lint = subprocess.run(
        ["verilator", "--lint-only", "-Wall", "-Wno-fatal", "--timing",
         "counter.sv", "tb_counter.sv"],
        cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    if lint.returncode != 0:
        print(lint.stdout, file=sys.stderr)
        return lint.returncode
    build = subprocess.run(
        ["verilator", "--binary", "--timing", "-Wno-fatal", "--trace-fst",
         "--top-module", "tb_counter", "counter.sv", "tb_counter.sv"],
        cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=600)
    if build.returncode != 0:
        print(build.stdout, file=sys.stderr)
        return build.returncode
    sim = subprocess.run(
        [str(workdir / "obj_dir" / "Vtb_counter")],
        cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    if sim.returncode != 0:
        print(sim.stdout, file=sys.stderr)
        return sim.returncode
    if "TEST PASSED" not in sim.stdout:
        print(sim.stdout, file=sys.stderr)
        return 1
    return 0


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else "run"
    if command == "manifest":
        print(MANIFEST_PATH.read_text(encoding="utf-8"), end="")
        return 0
    if command == "smoke":
        return _smoke()
    if command == "register":
        register.main(sys.argv[2:])
        return 0
    if command != "run":
        print(
            "usage: verilator-workload {run [PLAN DATASET OUTPUT]|manifest|smoke|register}",
            file=sys.stderr,
        )
        return 2
    plan = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/workspace/input/run.json")
    dataset = Path(sys.argv[3]) if len(sys.argv) > 3 else Path("/workspace/input/dataset")
    output = Path(sys.argv[4]) if len(sys.argv) > 4 else Path("/workspace/output")
    try:
        summary = execute(plan, dataset, output)
    except InputError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 64
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
