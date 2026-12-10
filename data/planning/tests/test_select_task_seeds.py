import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class SelectTaskSeedsTests(unittest.TestCase):
    def test_role_override_refreshes_related_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            candidates = workspace / "candidates.jsonl"
            candidates.write_text(
                json.dumps(
                    {
                        "file_path": "tests/parser/diagnostic.sv",
                        "cluster_id": "C1",
                        "file_role": "hdl_testbench",
                        "test_intent": "expected_success",
                        "role_origin": "inferred",
                        "role_confidence": "medium",
                        "role_evidence": ["old evidence"],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            routing = workspace / "routing.jsonl"
            routing.write_text(
                json.dumps(
                    {
                        "file_path": "tests/parser/diagnostic.sv",
                        "is_suitable": True,
                        "selected_for_task": "code_completion",
                        "file_role": "negative_test",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            output_dir = workspace / "seeds"

            subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "src" / "select_task_seeds.py"),
                    "--candidates",
                    str(candidates),
                    "--routing",
                    str(routing),
                    "--output-dir",
                    str(output_dir),
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            seed = json.loads(
                (output_dir / "code_completion_seeds.jsonl").read_text(encoding="utf-8")
            )
            self.assertEqual(seed["file_role"], "negative_test")
            self.assertEqual(seed["test_intent"], "expected_failure")
            self.assertEqual(seed["role_origin"], "provided")
            self.assertEqual(
                seed["role_evidence"], ["file role supplied by routing decision"]
            )


if __name__ == "__main__":
    unittest.main()
