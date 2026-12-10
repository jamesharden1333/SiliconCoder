"""Exercise format feedback through the executor, using no live model calls."""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))
sys.path.insert(0, str(BASE / 'src/workflow'))
import run_codex_batch_plans as jobs
import stages
from execution.invalid_generation_policy import (InvalidGenerationDiscarded,
    response_error_details)


class FormatFeedbackRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.w = SimpleNamespace(root=self.root, config={'codex': 'fixture', 'model_timeout': 10, 'model_api': {}})
        self.good = {'decisions': [{'file_path': 'a', 'clusters': [
            {'cluster_name': 'Logic', 'scope': 'Observable behavior'}]}]}
        self.valid = json.dumps(self.good)
        self.truncated = self.valid[:-2]
        env = patch.dict(os.environ, {'WORKFLOW_INVALID_GENERATION_LIMIT': '0'})
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def check(decision):
        clusters = decision.get('clusters')
        if not isinstance(clusters, list) or not clusters:
            raise ValueError('clusters must be a nonempty list')

    def call(self):
        return stages.decision_call(self.w, 'taxonomy-test', 'Original task', ['a'], self.check)

    @contextmanager
    def executor(self, responses):
        remaining = iter(responses)
        prompts = []

        class Input(io.StringIO):
            def close(self):
                prompts.append(self.getvalue())
                super().close()

        class Process:
            def __init__(self, command, **kwargs):
                response = next(remaining)
                self.returncode = 0
                if isinstance(response, tuple):
                    self.returncode, response = response
                self.stdin = Input()
                self.pid = 12345
                if response is not None:
                    Path(command[command.index('--output-last-message') + 1]).write_text(response)

            def poll(self):
                return self.returncode

        with patch.object(jobs.subprocess, 'Popen', side_effect=Process) as launch, \
             patch.object(jobs, 'transport_overrides', return_value=([], None)), \
             patch.object(jobs.time, 'sleep'):
            yield launch, prompts

    def test_default_retries_syntax_then_schema_and_caches_only_checked_success(self):
        bad_schema = json.dumps({'decisions': [{'file_path': 'a'}]})
        with self.executor([self.truncated, bad_schema, self.valid]) as (launch, prompts):
            self.assertEqual(self.call(), self.good['decisions'])
        self.assertEqual(launch.call_count, 3)
        self.assertIn('"kind": "json_parse"', prompts[1])
        self.assertIn('unclosed_containers_outer_to_inner', prompts[1])
        self.assertIn('不能仅据此添加逗号', prompts[1])
        self.assertIn('clusters must be a nonempty list', prompts[2])
        self.assertNotIn('"kind": "json_parse"', prompts[2])
        self.assertTrue(all(p.startswith('Original task') for p in prompts))
        finals = sorted((self.root / 'semantic/jobs').glob('*/*/attempt-*.final.txt'))
        self.assertEqual(finals[0].read_text(), self.truncated)
        self.assertEqual(len(list((self.root / 'semantic/jobs').glob('*/*/result.json'))), 1)
        statuses = [json.loads(p.read_text()) for p in sorted(
            (self.root / 'semantic/jobs').glob('*/*/attempt-*.status.json'))]
        self.assertEqual([s['state'] for s in statuses], ['failed', 'failed', 'complete'])
        details = statuses[0]['error_details']
        self.assertEqual(details['position'], len(self.truncated))
        self.assertEqual(details['unclosed_containers_outer_to_inner'], ['{', '['])

    def test_default_failure_limit_has_no_nested_blind_retries(self):
        with self.executor([self.truncated] * 3) as (launch, prompts):
            with self.assertRaisesRegex(InvalidGenerationDiscarded, 'Discarded after 3'):
                self.call()
        self.assertEqual(launch.call_count, 3)
        self.assertFalse(list((self.root / 'semantic/jobs').glob('*/*/result.json')))

    def test_transport_failures_receive_generation_feedback_and_discard(self):
        with self.executor([(1, self.truncated)] * 3) as (launch, prompts):
            with self.assertRaisesRegex(InvalidGenerationDiscarded, 'Responses API exit status 1'):
                self.call()
        self.assertEqual(launch.call_count, 3)
        self.assertEqual(prompts[0], 'Original task')
        self.assertIn('Responses API exit status 1', prompts[1])
        self.assertIn('generation', prompts[2])
        for p in (self.root / 'semantic/jobs').glob('*/*/attempt-*.status.json'):
            self.assertFalse(json.loads(p.read_text())['invalid_response'])

    def test_policy_keeps_diagnostics_and_reuses_validated_success(self):
        self.w.config['invalid_generation_limit'] = 3
        with self.executor([self.truncated, self.valid]) as (launch, prompts):
            self.assertEqual(self.call(), self.good['decisions'])
            self.assertEqual(self.call(), self.good['decisions'])
        self.assertEqual(launch.call_count, 2)
        path = next((self.root / 'semantic/invalid_generations').glob('*/*/policy.json'))
        ledger = json.loads(path.read_text())
        failure = ledger['attempts'][0]
        self.assertEqual(ledger['status'], 'complete')
        self.assertEqual(failure['error_details']['kind'], 'json_parse')
        self.assertEqual(Path(failure['response_file']).read_text(), self.truncated)
        self.assertEqual(failure['prompt_sha256'], hashlib.sha256(b'Original task').hexdigest())
        self.assertIn('unclosed_containers_outer_to_inner', prompts[1])

    def test_environment_policy_exhaustion_does_not_start_another_retry_loop(self):
        with patch.dict(os.environ, {'WORKFLOW_INVALID_GENERATION_LIMIT': '3'}), \
             self.executor([self.truncated] * 3) as (launch, prompts):
            with self.assertRaises(InvalidGenerationDiscarded):
                self.call()
            with self.assertRaises(InvalidGenerationDiscarded):
                self.call()
        self.assertEqual(launch.call_count, 3)

    def test_scalar_record_is_a_format_error_instead_of_attribute_error(self):
        with self.executor(['{"decisions":[null]}', self.valid]) as (launch, prompts):
            self.assertEqual(self.call(), self.good['decisions'])
        self.assertEqual(launch.call_count, 2)
        self.assertIn('response records must be objects', prompts[1])

    def test_old_cache_is_semantically_rechecked_before_reuse(self):
        digest = hashlib.sha256(b'Original task').hexdigest()
        from execution.responses_worker import api_job_key
        path = self.root / 'semantic/jobs' / api_job_key('taxonomy-test-schema0', {}) / digest[:16] / 'result.json'
        jobs.atomic_json(path, {'response': {'decisions': [{'file_path': 'a'}]}})
        with self.executor([self.valid]) as (launch, prompts):
            self.assertEqual(self.call(), self.good['decisions'])
        self.assertEqual(launch.call_count, 1)
        self.assertIn('clusters must be a nonempty list', prompts[0])

    def test_diagnostics_ignore_brackets_and_escaped_quotes_inside_strings(self):
        doc = json.dumps({'decisions': [{'scope': 'brackets } ] [ and quote " and slash \\'}]})[:-2]
        with self.assertRaises(json.JSONDecodeError) as error:
            json.loads(doc)
        details = response_error_details(error.exception)
        self.assertEqual(details['unclosed_containers_outer_to_inner'], ['{', '['])
        self.assertTrue(details['at_end'])
        self.assertNotIn('unterminated_string', details)
        self.assertLessEqual(len(details['response_tail']), 240)

    def test_bare_markdown_fence_is_retried_as_invalid_json(self):
        with self.executor([chr(96) * 3, self.valid]) as (launch, prompts):
            self.assertEqual(self.call(), self.good['decisions'])
        self.assertEqual(launch.call_count, 2)
        self.assertIn('"kind": "json_parse"', prompts[1])


if __name__ == '__main__':
    unittest.main()
