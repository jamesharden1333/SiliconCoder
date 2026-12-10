import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from file_context import default_test_intent, file_context


class FileContextTests(unittest.TestCase):
    def test_rtl_module_is_identified_from_source(self):
        context = file_context(
            "rtl/counter.sv",
            "module counter(input logic clk); always_ff @(posedge clk) begin end endmodule\n",
        )
        self.assertEqual(context["language"], "systemverilog")
        self.assertEqual(context["file_role"], "rtl_module")
        self.assertEqual(context["test_intent"], "not_a_test")
        self.assertTrue(context["source_profile"]["has_behavioral_logic"])

    def test_rtl_source_evidence_overrides_testbench_path_hint(self):
        context = file_context(
            "tests/testbench/priority_encoder.sv",
            """module priority_encoder(input logic [3:0] req, output logic [1:0] grant);
always_comb begin
  grant = '0;
  if (req[3]) grant = 2'd3;
end
endmodule
""",
        )
        self.assertEqual(context["file_role"], "rtl_module")

    def test_negative_parser_test_preserves_expected_failure_intent(self):
        context = file_context("tests/parser/invalid/case.sv", "module broken( ; endmodule\n")
        self.assertEqual(context["file_role"], "negative_test")
        self.assertEqual(context["test_intent"], "expected_failure")

    def test_explicit_role_overrides_heuristic(self):
        context = file_context(
            "tests/example.py",
            "def test_value(): pass\n",
            {
                "file_role": "test_generator",
                "test_intent": "expected_success",
                "role_evidence": ["routing review identified generated cases"],
            },
        )
        self.assertEqual(context["file_role"], "test_generator")
        self.assertEqual(context["role_origin"], "provided")
        self.assertEqual(context["role_evidence"], ["routing review identified generated cases"])

    def test_inferred_origin_survives_prompt_repackaging(self):
        context = file_context(
            "rtl/counter.sv",
            "module counter; endmodule\n",
            {
                "file_role": "rtl_module",
                "role_origin": "inferred",
                "role_confidence": "high",
            },
        )
        self.assertEqual(context["role_origin"], "inferred")

    def test_pcell_role_uses_source_evidence(self):
        context = file_context(
            "layout/device.py",
            "class Device(pya.PCellDeclarationHelper):\n    def produce_impl(self): pass\n",
        )
        self.assertEqual(context["file_role"], "pcell")

    def test_python_config_without_functions_has_no_behavioral_logic(self):
        context = file_context(
            "src/settings.py",
            "NAME = 'demo'\nTIMEOUT = 30\nOPTIONS = {'strict': True}\n",
        )
        self.assertEqual(context["file_role"], "implementation")
        self.assertFalse(context["source_profile"]["has_behavioral_logic"])

    def test_header_only_implementation_is_not_treated_as_declaration_only(self):
        source = """template <typename T>
T clamp_value(T value, T low, T high) {
    if (value < low) {
        return low;
    }
    if (value > high) {
        return high;
    }
    return value;
}
"""
        context = file_context("include/clamp.hpp", source)
        self.assertEqual(context["file_role"], "implementation")
        self.assertTrue(context["source_profile"]["has_behavioral_logic"])

    def test_documentation_javascript_is_not_product_implementation(self):
        context = file_context(
            "docs/html/javascript/main.js",
            "function search(value) { return value; }\n",
        )
        self.assertEqual(context["file_role"], "generated_source")

    def test_negative_role_alias_has_failure_intent(self):
        self.assertEqual(default_test_intent("negative-parser-test"), "expected_failure")


if __name__ == "__main__":
    unittest.main()
