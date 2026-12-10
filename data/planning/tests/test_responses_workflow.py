"""Real HTTP/subprocess boundary with a local fake Responses server; no live calls."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))
import run_codex_batch_plans as jobs
from execution.responses_worker import validate_config, resolve_credentials


class ResponsesWorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.requests = []
        self.responses = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.requests.append((self.path, self.headers.get('Authorization'), body))
                status, response, delay = owner.responses.pop(0)
                time.sleep(delay)
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                try:
                    self.wfile.write(json.dumps(response).encode())
                except BrokenPipeError:
                    pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.api = {'base_url': 'http://127.0.0.1:%d/v1' % self.server.server_port,
                    'api_key_env': 'WORKFLOW_TEST_API_KEY'}
        self.env = patch.dict(os.environ, {'WORKFLOW_TEST_API_KEY': 'REDACTED_CREDENTIAL'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.good = {'decisions': [{'file_path': 'a', 'clusters': [{'cluster_name': 'Logic'}]}]}
        self.job = {'key': 'taxonomy-test', 'prompt': 'Return JSON decisions for a',
                    'response_key': 'decisions', 'expected_paths': ['a']}

    def reply(self, text=None, **changes):
        response = {'status': 'completed', 'model': 'gpt-6-astra',
                    'output': [{'type': 'message', 'content': [
                        {'type': 'output_text', 'text': text or json.dumps(self.good)}]}],
                    'usage': {'input_tokens': 10, 'output_tokens': 20}}
        response.update(changes)
        self.responses.append((200, response, 0))

    def run_job(self, **kwargs):
        with patch.object(jobs, 'transport_overrides', side_effect=AssertionError('CLI config accessed')):
            return jobs.run_codex_job(self.job, root=self.root, api_config=self.api, timeout=kwargs.pop('timeout', 5), **kwargs)

    def test_request_cache_and_model_isolation(self):
        self.reply()
        result = self.run_job()
        self.assertEqual(result['key'], self.job['key'])
        self.assertEqual(result['engine'], 'openai_api')
        self.assertEqual(result['response'], self.good)
        path, auth, payload = self.requests[0]
        self.assertEqual(path, '/v1/responses')
        self.assertEqual(auth, 'Bearer REDACTED_CREDENTIAL')
        self.assertEqual(payload['model'], 'gpt-6-astra')
        self.assertEqual(payload['reasoning'], {'effort': 'medium'})
        self.assertEqual(payload['text']['format']['type'], 'json_object')
        self.assertNotIn('temperature', payload)
        self.assertEqual(self.run_job()['response'], self.good)
        self.assertEqual(len(self.requests), 1)
        self.api['reasoning_effort'] = 'high'
        self.reply()
        self.run_job()
        self.assertEqual(len(self.requests), 2)
        for path in self.root.rglob('*'):
            if path.is_file():
                self.assertNotIn('REDACTED_CREDENTIAL', path.read_text())

    def test_http_then_json_failure_feedback_and_success(self):
        self.responses.append((429, {'error': {'message': 'rate limit'}}, 0))
        self.reply('{"decisions":[')
        self.reply()
        result = self.run_job()
        self.assertEqual(result['response'], self.good)
        self.assertEqual(len(self.requests), 3)
        self.assertIn('HTTP 429', self.requests[1][2]['input'])
        self.assertIn('json_parse', self.requests[2][2]['input'])
        self.assertIn('unclosed_containers', self.requests[2][2]['input'])

    def test_incomplete_and_refusal_discard_persistently(self):
        self.reply(status='incomplete', incomplete_details={'reason': 'max_output_tokens'})
        self.reply(output=[{'type': 'message', 'content': [{'type': 'refusal', 'refusal': 'no'}]}])
        self.reply(output=[])
        result = self.run_job()
        self.assertTrue(result['discarded_invalid'])
        self.assertEqual(result['failure_count'], 3)
        self.assertIn('max_output_tokens', self.requests[1][2]['input'])
        self.assertTrue(self.run_job()['discarded_invalid'])
        self.assertEqual(len(self.requests), 3)

    def test_timeout_kills_child_and_shares_failure_budget(self):
        for _ in range(3):
            self.responses.append((200, {}, .8))
        start = time.monotonic()
        result = self.run_job(timeout=.3)
        self.assertTrue(result['discarded_invalid'])
        self.assertLess(time.monotonic() - start, 5)
        self.assertFalse(jobs.ACTIVE_PROCESSES)

    def test_legacy_cache_cannot_suppress_api_call(self):
        import hashlib
        path = self.root / 'jobs' / self.job['key'] / hashlib.sha256(self.job['prompt'].encode()).hexdigest()[:16]
        jobs.atomic_json(path / 'result.json', {'response': self.good, 'engine': 'codex'})
        self.reply()
        self.assertEqual(self.run_job()['engine'], 'openai_api')
        self.assertEqual(len(self.requests), 1)

    def test_credentials_configuration_and_no_shell_execution(self):
        with self.assertRaises(ValueError):
            validate_config({'api_key': 'secret'})
        env_file = self.root / 'key.env'
        env_file.write_text('export CUSTOM_KEY="literal$(not-executed)"\n')
        self.assertEqual(resolve_credentials({'api_key_env': 'CUSTOM_KEY', 'env_file': str(env_file)}), 'literal$(not-executed)')
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(ValueError, 'Missing API credential'):
            resolve_credentials({})


if __name__ == '__main__':
    unittest.main()
