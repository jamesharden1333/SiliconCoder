"""Verify workflow transport selection without contacting a model service."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE/'src/workflow'))
sys.path.insert(0, str(BASE/'src'))
from config import load_config
import stages

class CodexBackendTests(unittest.TestCase):
    def config(self, backend):
        raw = json.loads((BASE/'configs/software/rtl.json').read_text())
        raw['extends'] = str(BASE/'configs/workflow.defaults.json')
        raw['model_backend'] = backend
        raw['model_api'] = {'base_url': 'http://unused.invalid/v1'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'config.json'
            path.write_text(json.dumps(raw))
            return load_config(path)

    def test_codex_ignores_stale_api_config(self):
        with patch('execution.responses_worker.validate_config', side_effect=AssertionError('API path used')):
            config = self.config('codex')
        self.assertIsNone(config['model_api'])
        self.assertEqual(Path(config['codex']).name, 'codex')

    def test_explicit_api_still_supported(self):
        config = self.config('openai_api')
        self.assertEqual(config['model_api']['base_url'], 'http://unused.invalid/v1')

    def test_all_planner_stages_receive_codex_not_api(self):
        config = self.config('codex')
        with tempfile.TemporaryDirectory() as tmp:
            w = SimpleNamespace(config=config, root=Path(tmp), artifact=lambda stage, key: Path(tmp)/key)
            command = stages.planner_command(w)
            self.assertIn('--codex', command)
            self.assertNotIn('--api-config', command)
            self.assertFalse((Path(tmp)/'model_api.json').exists())
            response = {'response': {'decisions': [{'file_path': 'test.v'}]}}
            with patch.object(stages, 'run_codex_job', return_value=response) as call:
                stages.decision_call(w, 'test', 'prompt', ['test.v'], lambda row: None)
            self.assertIsNone(call.call_args.kwargs['api_config'])
            self.assertEqual(call.call_args.kwargs['codex'], config['codex'])

    def test_codex_preflight_does_not_require_api_credentials(self):
        config = self.config('codex')
        with tempfile.TemporaryDirectory() as tmp:
            config['software']['source_root'] = tmp
            w = SimpleNamespace(config=config, root=Path(tmp))
            with patch.dict('os.environ', {'SUMMARY_MODEL': 'fixture', 'OPENAI_API_KEY': 'fixture'}), patch('shutil.which', return_value='/bin/codex'), patch('execution.responses_worker.resolve_credentials', side_effect=AssertionError('API credentials used')):
                result, _ = stages.preflight(w)
            report = json.loads(Path(result['report']).read_text())
            self.assertEqual(report['planner'], 'Codex CLI')

if __name__ == '__main__':
    unittest.main()
