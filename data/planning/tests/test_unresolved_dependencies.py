import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from batch_plan_packets import planning_packets


class Support(list):
    missing_dependencies = [{
        "kind": "c_include",
        "name": "project/missing.h",
        "line": 1,
        "status": "no_matching_inventory_path",
    }]


class UnresolvedDependencyTests(unittest.TestCase):
    def test_packet_records_unresolved_dependency_without_rejecting_seed(self):
        row = {
            "file_path": "repo/seed.cc",
            "source_sha256": "a" * 64,
            "seed_id": "yosys_seed_00001",
            "source_index": 1,
            "function_summary": "implementation",
        }
        packet_source = {
            "file_path": row["file_path"],
            "source_sha256": row["source_sha256"],
            "source_excerpt": {"segments": [{
                "line_start": 1, "line_end": 1, "text": "int value = 1;\n",
            }]},
        }
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory)
            source = cache / row["file_path"]
            source.parent.mkdir(parents=True)
            source.write_text('#include "project/missing.h"\n')
            with patch("batch_plan_packets.ensure_cached", return_value=source), \
                    patch("batch_plan_packets.source_packet", return_value=packet_source), \
                    patch("batch_plan_packets.supporting_packets", return_value=Support()):
                packets = planning_packets(
                    "debug", [row], [row], cache,
                    source_cache=cache, dependency_inventory=[row], software="yosys",
                )
        self.assertEqual(len(packets), 1)
        self.assertEqual(
            packets[0]["unresolved_direct_dependencies"][0]["name"],
            "project/missing.h",
        )
        self.assertIn("numbered_lines", packets[0]["seed"]["source_excerpt"]["segments"][0])


if __name__ == "__main__":
    unittest.main()
