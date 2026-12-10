"""Generation faults share one persistent budget and never poison later work."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE/'src'))
sys.path.insert(0, str(BASE/'src/workflow'))
import run_codex_batch_plans as jobs
import run_task_plans as planner
import summarize_code as summary
import stages
from execution.invalid_generation_policy import run_with_invalid_limit, InvalidGenerationDiscarded
from test_routing_partial import rejected


class UnifiedGenerationRetriesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.job = {'key': 'planning-fixture', 'prompt': 'original task',
                    'response_key': 'plans', 'expected_paths': ['a']}

    def legacy(self, job, errors):
        digest = hashlib.sha256(job['prompt'].encode()).hexdigest()
        directory = self.root/'jobs'/job['key']/digest[:16]
        directory.mkdir(parents=True, exist_ok=True)
        (directory/'prompt.txt').write_text(job['prompt'])
        for n, error in enumerate(errors, 1):
            jobs.atomic_json(directory/f'attempt-{n:03d}.status.json',
                             {'state': 'failed', 'prompt_sha256': digest, 'error': error})
            (directory/f'attempt-{n:03d}.final.txt').write_text('unchanged raw output')
        return directory

    def test_legacy_mixed_three_failures_prevent_fourth_request(self):
        directory = self.legacy(self.job, ['response membership mismatch', 'Extra data: column 12', 'timeout'])
        with patch.object(jobs, '_run_codex_job', side_effect=AssertionError('fourth request')):
            result = jobs.run_codex_job(self.job, root=self.root, codex='fixture')
            again = jobs.run_codex_job(self.job, root=self.root, codex='fixture')
        self.assertTrue(result['discarded_invalid'])
        self.assertEqual(again['failure_count'], 3)
        self.assertEqual([p.read_text() for p in directory.glob('*.final.txt')], ['unchanged raw output']*3)

    def test_legacy_two_failures_leave_only_one_request_with_feedback(self):
        self.legacy(self.job, ['membership', 'connection reset'])
        calls = []
        def invoke(job):
            calls.append(job)
            return {'error': 'timeout'}
        result = run_with_invalid_limit(self.job, invoke, self.root)
        self.assertEqual(len(calls), 1)
        self.assertIn('connection reset', calls[0]['prompt'])
        self.assertEqual(result['failure_count'], 3)

    def test_legacy_schema_retries_share_budget(self):
        job = {**self.job, 'key': 'taxonomy-fixture-schema0', 'response_key': 'decisions'}
        self.legacy(job, ['parse failed'])
        for n in (1, 2):
            self.legacy({**job, 'key': 'taxonomy-fixture-schema'+str(n),
                         'prompt': job['prompt']+'\n上次输出未通过校验。\nerror '+str(n)}, ['schema error'])
        result = run_with_invalid_limit(job, lambda _: self.fail('fourth call'), self.root)
        self.assertTrue(result['discarded_invalid'])
        self.assertEqual(result['failure_count'], 3)

    def test_intentional_interrupt_keeps_budget_available(self):
        result = run_with_invalid_limit(self.job, lambda _: {'error': 'interrupted_before_start'}, self.root)
        self.assertNotIn('discarded_invalid', result)
        ledger = json.loads(Path(result['policy_log']).read_text())
        self.assertEqual(ledger['failure_count'], 0)
        result = run_with_invalid_limit(self.job, lambda _: {'response': {'plans': []}}, self.root)
        self.assertNotIn('error', result)

    def test_timeout_exception_consumes_budget_and_persists_diagnostics(self):
        def invoke(job):
            raise TimeoutError('request exceeded 1200 seconds')
        result = run_with_invalid_limit(self.job, invoke, self.root)
        self.assertEqual(result['failure_count'], 3)
        self.assertTrue(all(a['error_details']['kind'] == 'generation' for a in result['failed_attempts']))
        run_with_invalid_limit(self.job, lambda _: self.fail('discarded task retried'), self.root)

    def test_membership_error_identifies_missing_and_wrong_paths(self):
        with self.assertRaises(ValueError) as error:
            jobs.validate_job_response({'plans': [{'seed_file': 'wrong'}, {'seed_file': 'wrong'}]}, self.job)
        details = str(error.exception)
        for expected in ('missing_paths', 'unexpected_paths', 'duplicate_paths', 'wrong', 'a'):
            self.assertIn(expected, details)

    def test_partial_routing_preserves_valid_peers_and_discards_only_unresolved(self):
        job = {**self.job, 'key': 'routing-fixture', 'response_key': 'decisions', 'expected_paths': ['a', 'b', 'c']}
        responses = iter([
            {'response': {'decisions': [rejected('a')]}, 'record_errors': {'b': 'missing', 'c': 'missing'}},
            {'response': {'decisions': [rejected('b')]}, 'record_errors': {'a': 'missing', 'c': 'bad score'}},
            {'error': 'timeout'},
        ])
        calls = []
        def invoke(current):
            calls.append(current)
            return next(responses)
        result = run_with_invalid_limit(job, invoke, self.root)
        self.assertEqual(len(calls), 3)
        self.assertEqual([r['file_path'] for r in result['response']['decisions']], ['a', 'b'])
        self.assertEqual(result['discarded_paths'], ['c'])
        self.assertIn('bad score', calls[2]['prompt'])
        again = run_with_invalid_limit(job, lambda _: self.fail('fourth call'), self.root)
        self.assertEqual(again['discarded_paths'], ['c'])

    def planning_item(self):
        source = {'file_path': 'a', 'source_sha256': 'hash', 'seed_id': 'seed', 'source_index': 1}
        packet = {'seed_file': 'a', 'seed': {'source_excerpt': {'segments': []}}}
        return ('debug', [source], self.job, [packet])

    def result(self, job, response):
        return {'key': job['key'], 'engine': 'fixture', 'prompt_sha256': 'hash',
                'completed_at': 0, 'transport_status': 'fixture', 'response': response}

    def test_plan_field_failure_is_regenerated_before_caching(self):
        calls = []
        def backend(job, **kwargs):
            calls.append(job)
            response = {'plans': [{'seed_file': 'a', 'is_suitable': True}]}
            job['_response_check'](response)
            return self.result(job, response)
        def validate(plan, root, **kwargs):
            raise ValueError('required answer is missing')
        with patch.object(jobs, '_run_codex_job', side_effect=backend):
            outcome = planner.process_planning_batch(self.planning_item(),
                lambda job: jobs.run_codex_job(job, root=self.root, codex='fixture'),
                generation_only=True, validate=validate)
        self.assertEqual(len(calls), 3)
        self.assertIn('required answer is missing', calls[1]['prompt'])
        self.assertNotIn('error', outcome)
        self.assertEqual(outcome['rejected']['a']['state'], 'invalid_generation_discarded')

    def test_review_exhaustion_is_terminal_rejection_not_batch_error(self):
        calls = []
        def backend(job, **kwargs):
            calls.append(job)
            response = ({'plans': [{'seed_file': 'a', 'is_suitable': True}]} if job['key'].startswith('planning-')
                        else {'decisions': [{'file_path': 'a', 'approved': 'not boolean'}]})
            jobs.validate_job_response(response, job)
            if job.get('_response_check'):
                job['_response_check'](response)
            return self.result(job, response)
        with patch.object(jobs, '_run_codex_job', side_effect=backend):
            outcome = planner.process_planning_batch(self.planning_item(),
                lambda job: jobs.run_codex_job(job, root=self.root, codex='fixture'),
                validate=lambda plan, *args, **kw: plan, review_prompt_builder=lambda *args: 'review task')
        self.assertEqual(len(calls), 4)
        self.assertNotIn('error', outcome)
        self.assertEqual(outcome['rejected']['a']['stage'], 'semantic_review')


class SummaryGenerationRetriesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.kwargs = dict(api_key='fixture', base_url='https://fixture.invalid', model='fixture',
                           source='return 1', timeout=1, retries=99, policy_root=self.root, task_key='summary-fixture')

    def test_summary_mixed_errors_get_feedback_then_success_is_reused(self):
        responses = iter(['{bad json', '{"choices":[]}', '{"choices":[{"message":{"content":"返回常量。"}}]}'])
        requests = []
        def request(req, **kwargs):
            requests.append(json.loads(req.data))
            return io.BytesIO(next(responses).encode())
        with patch.object(summary.urllib.request, 'urlopen', side_effect=request) as call:
            self.assertEqual(summary.summarize(**self.kwargs), '返回常量。')
            self.assertEqual(summary.summarize(**self.kwargs), '返回常量。')
        self.assertEqual(call.call_count, 3)
        self.assertIn('json_parse', requests[1]['messages'][-1]['content'])
        self.assertIn('list index out of range', requests[2]['messages'][-1]['content'])
        self.assertEqual(len(list(self.root.glob('jobs/*/*/*.final.txt'))), 3)

    def test_summary_timeouts_are_terminal_and_later_file_still_succeeds(self):
        with patch.object(summary.urllib.request, 'urlopen', side_effect=TimeoutError('request timeout')) as call:
            with self.assertRaises(InvalidGenerationDiscarded): summary.summarize(**self.kwargs)
            with self.assertRaises(InvalidGenerationDiscarded): summary.summarize(**self.kwargs)
        self.assertEqual(call.call_count, 3)
        with patch.object(summary.urllib.request, 'urlopen', return_value=io.BytesIO(
                b'{"choices":[{"message":{"content":"valid summary"}}]}')):
            self.assertEqual(summary.summarize(**{**self.kwargs, 'task_key': 'summary-next'}), 'valid summary')

    def test_empty_normalized_summary_is_not_accepted(self):
        with self.assertRaises(ValueError):
            summary.response_text({'choices': [{'message': {'content': chr(96)*2+'""'+chr(96)*2}}]})

    def test_summary_runner_records_discards_and_continues_on_resume(self):
        source = self.root/'sources';source.mkdir()
        (source/'bad.py').write_text('bad source')
        (source/'good.py').write_text('good source')
        output = self.root/'summaries.jsonl'
        requests = []
        def request(req, **kwargs):
            requests.append(json.loads(req.data))
            if 'bad source' in json.loads(req.data)['messages'][1]['content']:
                raise TimeoutError('request timeout')
            return io.BytesIO(b'{"choices":[{"message":{"content":"valid summary"}}]}')
        argv = ['summarize', '--config', str(self.root/'missing.json'), '--model', 'fixture',
                '--source-root', str(source), '--output', str(output), '--workers', '1']
        with patch.object(sys, 'argv', argv), patch.dict(summary.os.environ, {'OPENAI_API_KEY': 'fixture'}), \
             patch.object(summary.urllib.request, 'urlopen', side_effect=request):
            summary.main()
            summary.main()
        self.assertEqual(len(requests), 4)
        self.assertEqual([r['file_path'] for r in stages.rows(output)], ['good.py'])
        self.assertEqual([r['file_path'] for r in stages.rows(self.root/'summaries.discarded.jsonl')], ['bad.py'])
        summary.USAGE_LOG_PATH = None


if __name__ == '__main__':
    unittest.main()
