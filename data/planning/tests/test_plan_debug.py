import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PlanDebugTests(unittest.TestCase):
    def test_cli_routes_each_file_by_its_software(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            source_root = workspace / "source"
            source_root.mkdir()
            slang_source = "module counter(input logic clk); always_ff @(posedge clk) begin end endmodule\n"
            yosys_source = "void run_pass() { if (enabled) rewrite_design(); }\n"
            (source_root / "counter.sv").write_text(slang_source, encoding="utf-8")
            (source_root / "pass.cpp").write_text(yosys_source, encoding="utf-8")

            inputs = workspace / "inputs.jsonl"
            inputs.write_text(
                "\n".join(
                    json.dumps(row)
                    for row in (
                        {
                            "software": "Slang",
                            "file_path": "counter.sv",
                            "source_sha256": hashlib.sha256(
                                slang_source.encode()
                            ).hexdigest(),
                        },
                        {
                            "software": "yosys",
                            "file_path": "pass.cpp",
                            "source_sha256": hashlib.sha256(
                                yosys_source.encode()
                            ).hexdigest(),
                        },
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            output = workspace / "debug_prompts.jsonl"

            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "plan_debug.py"),
                    "--input",
                    str(inputs),
                    "--source-root",
                    str(source_root),
                    "--output",
                    str(output),
                    "--min-code-lines",
                    "1",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            rows = [
                json.loads(line)
                for line in output.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 2)
            self.assertTrue(rows[0]["seed_id"].startswith("debug_"))
            self.assertIn('"software":"slang"', rows[0]["prompt"])
            self.assertIn('"name":"scope_binding"', rows[0]["prompt"])
            self.assertIn('"software":"yosys"', rows[1]["prompt"])
            self.assertIn('"name":"rtlil_connectivity_and_mapping"', rows[1]["prompt"])
            packet = json.loads(rows[0]["prompt"].split("DEBUG_INPUT:\n", 1)[1])
            self.assertEqual(set(packet), {"software", "debug_presets", "source", "minimum_significant_lines"})
            self.assertEqual(
                set(packet["source"]),
                {"file_path", "source_sha256", "significant_lines", "source_excerpt"},
            )
            self.assertIn('"invariant":"', rows[0]["prompt"])
            self.assertIn('"significant_lines":', rows[0]["prompt"])
            self.assertIn('"source_excerpt":', rows[0]["prompt"])
            self.assertNotIn('"software_context"', rows[0]["prompt"])
            self.assertNotIn('"debug_preset_rules"', rows[0]["prompt"])
            self.assertNotIn('"source_signals"', rows[0]["prompt"])
            self.assertNotIn('"dependencies"', rows[0]["prompt"])
            self.assertNotIn('"build_context"', rows[0]["prompt"])
            self.assertNotIn('verification', rows[0]["prompt"])

    def test_cli_passes_short_seed_to_one_pass_prompt_for_model_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            source_root = workspace / "source"
            source_root.mkdir()
            source = "#pragma once\nint value();\n"
            (source_root / "value.hpp").write_text(source, encoding="utf-8")
            inputs = workspace / "inputs.jsonl"
            inputs.write_text(
                json.dumps(
                    {
                        "software": "slang",
                        "file_path": "value.hpp",
                        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            output = workspace / "debug_prompts.jsonl"

            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "plan_debug.py"),
                    "--input",
                    str(inputs),
                    "--source-root",
                    str(source_root),
                    "--output",
                    str(output),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            prompt = json.loads(output.read_text(encoding="utf-8"))["prompt"]
            self.assertIn('"significant_lines":2', prompt)
            self.assertIn('"minimum_significant_lines":20', prompt)
            self.assertNotIn('"language":', prompt)
            self.assertNotIn('"file_role":', prompt)
            self.assertNotIn('"test_intent":', prompt)
            self.assertNotIn('"role_evidence":', prompt)
            self.assertNotIn('"dependencies"', prompt)
            self.assertNotIn('"build_context"', prompt)
            self.assertNotIn('verification', prompt)
            self.assertIn("返回 is_suitable=false", prompt)

    def test_cli_rejects_rows_without_software(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            source_root = workspace / "source"
            source_root.mkdir()
            (source_root / "source.cpp").write_text(
                "int value() { return 1; }\n", encoding="utf-8"
            )
            inputs = workspace / "inputs.jsonl"
            inputs.write_text('{"file_path":"source.cpp"}\n', encoding="utf-8")

            result = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "plan_debug.py"),
                    "--input",
                    str(inputs),
                    "--source-root",
                    str(source_root),
                    "--output",
                    str(workspace / "output.jsonl"),
                ],
                capture_output=True,
                text=True,
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("must contain software", result.stderr)


if __name__ == "__main__":
    unittest.main()
