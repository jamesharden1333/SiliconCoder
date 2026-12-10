import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from prepare_summary_sources import classify

class SummaryFilterTests(unittest.TestCase):
    def test_header_declarations_and_inline_implementation(self):
        self.assertEqual(classify('api.h', b'int run(int x);', 1)['bucket'], 'excluded')
        row = classify('api.hpp', b'int run(int x) { return x + 1; }', 1)
        self.assertEqual((row['bucket'], row['category']), ('eligible', 'header_implementation'))

    def test_ambiguous_header_is_preserved(self):
        row = classify('api.hpp', b'class Foo { Foo() : x(1) {} int x; };', 1)
        self.assertEqual(row['bucket'], 'review')

    def test_python_constant_config_excluded(self):
        row = classify('settings.py', b'NAME = "test"\nVALUES = [1, 2]\n', 1)
        self.assertEqual(row['category'], 'configuration_declarations')

    def test_macro_top_level_execution_survives(self):
        source = b'<klayout-macro><interpreter>python</interpreter><text>import pya\npya.Layout().create_cell("TOP")</text></klayout-macro>'
        row = classify('macro.lym', source, 1)
        self.assertEqual((row['bucket'], row['category']), ('eligible', 'layout_macros'))

    def test_rule_formats_and_pcell_survive(self):
        for path in ('rule.drc', 'rule.lydrc', 'rule.lvs', 'rule.lylvs'):
            self.assertTrue(classify(path, b'source("layout.gds")\ncompare()', 1)['summary_eligible'])
        source = b'class Cell(pya.PCellDeclarationHelper):\n def produce_impl(self):\n  self.cell.shapes(1).insert(pya.Box(0,0,10,10))'
        self.assertEqual(classify('cell.py', source, 1)['category'], 'pcell')

    def test_unknown_and_malformed_are_reviewed(self):
        self.assertEqual(classify('x.custom', b'custom behavior', 1)['bucket'], 'review')
        self.assertEqual(classify('x.lym', b'<broken>', 1)['bucket'], 'review')

    def test_short_code_preserved_separately(self):
        self.assertEqual(classify('x.py', b'def f(x):\n return x + 1')['category'], 'short_implementation')

    def test_all_inputs_accounted_for_and_manifest_controls_summary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); source = root/'input'; source.mkdir()
            (source/'api.h').write_text('int run(int x);')
            (source/'main.py').write_text('def run(x):\n return x + 1\n')
            (source/'unknown.xyz').write_text('unknown')
            output = root/'filtered'
            subprocess.run([sys.executable, str(ROOT/'src/prepare_summary_sources.py'), '--source-root', str(source), '--output', str(output), '--min-code-lines', '1'], check=True, capture_output=True)
            rows = [json.loads(line) for line in (output/'inventory.jsonl').read_text().splitlines()]
            self.assertEqual(len(rows), 3)
            for row in rows:
                self.assertEqual((output/row['categorized_path']).read_bytes(), (source/row['file_path']).read_bytes())
            result = subprocess.run([sys.executable, str(ROOT/'src/summarize_code.py'), '--source-root', str(output/'source'), '--input-manifest', str(output/'eligible.jsonl'), '--output', str(root/'summary.jsonl'), '--dry-run'], check=True, capture_output=True, text=True)
            self.assertIn('discovered 1 source files', result.stdout)

if __name__ == '__main__': unittest.main()
