import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from software_context import (
    SOFTWARE_CONTEXTS,
    SOFTWARE_DEBUG_PRESETS,
    debug_software_packet,
)


class SoftwareContextTests(unittest.TestCase):
    def test_each_supported_software_has_debug_presets(self):
        from runpy import run_path
        builtins = run_path(str(ROOT / "src/software_context.py"))
        self.assertEqual(set(builtins["SOFTWARE_CONTEXTS"]), set(builtins["SOFTWARE_DEBUG_PRESETS"]))
        for presets in builtins["SOFTWARE_DEBUG_PRESETS"].values():
            self.assertGreaterEqual(len(presets), 3)
            for preset in presets:
                self.assertTrue(preset["name"])
                self.assertTrue(preset["candidate_types"])
                self.assertTrue(preset["invariant"])
                self.assertTrue(preset["source_signals"])

    def test_packet_selects_software_specific_candidates(self):
        slang = debug_software_packet("Slang")
        yosys = debug_software_packet("yosys")

        self.assertEqual(slang["software"], "slang")
        self.assertEqual(yosys["software"], "yosys")
        self.assertNotEqual(slang["debug_presets"], yosys["debug_presets"])
        self.assertIn(
            "scope_binding", {item["name"] for item in slang["debug_presets"]}
        )
        self.assertIn(
            "rtlil_connectivity_and_mapping",
            {item["name"] for item in yosys["debug_presets"]},
        )
        self.assertNotIn("software_context", slang)
        self.assertNotIn("debug_preset_rules", slang)
        self.assertEqual(
            set(slang["debug_presets"][0]),
            {"name", "candidate_types", "invariant"},
        )

    def test_unknown_software_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "unknown software"):
            debug_software_packet("unknown")


if __name__ == "__main__":
    unittest.main()
