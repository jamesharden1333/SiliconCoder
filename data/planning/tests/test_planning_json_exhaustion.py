"""Malformed JSON exhausts one batch, not the remaining planning queue."""
from collections import Counter
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))
import run_codex_batch_plans as jobs
import run_task_plans as planner


class PlanningJsonExhaustionTests(unittest.TestCase):
    def job(self):
        return {'key': 'planning-debug-example', 'prompt': 'immutable prompt',
                'response_key': 'plans', 'expected_paths': ['a', 'b', 'c']}

    def record(self, root, job, count=3):
        digest = hashlib.sha256(job['prompt'].encode()).hexdigest()
        directory = root / 'jobs' / job['key'] / digest[:16]
        directory.mkdir(parents=True)
        for n in range(1, count + 1):
            text = '{"plans": [}}'
            try:
                jobs.parse_response(text)
            except json.JSONDecodeError as exc:
                error = str(exc)
            (directory / f'attempt-{n:03d}.final.txt').write_text(text)
            jobs.atomic_json(directory / f'attempt-{n:03d}.status.json',
                             {'state': 'failed', 'prompt_sha256': digest, 'error': error})
        return directory, digest

    def test_live_three_failures_stop_even_with_larger_retry_budget(self):
        class Process:
            def __init__(self, command, **kwargs):
                self.stdin = io.StringIO()
                self.returncode = 0
                self.pid = 12345
                Path(command[command.index('--output-last-message') + 1]).write_text('{"plans": [}}')
            def poll(self):
                return 0
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(jobs.subprocess, 'Popen', side_effect=Process) as launch, \
             patch.object(jobs, 'transport_overrides', return_value=([], None)), \
             patch.object(jobs.time, 'sleep'):
            result = jobs.run_codex_job(self.job(), root=Path(tmp), codex='fixture', retries=8)
            self.assertEqual(launch.call_count, 3)
            self.assertEqual(result['error_type'], 'generation_retry_exhausted')
            self.assertEqual(len(result['failed_attempts']), 3)
            self.assertFalse(list(Path(tmp).rglob('result.json')))

    def test_resume_skips_old_untyped_failures_without_fourth_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); job = self.job()
            self.record(root, job)
            with patch.object(jobs.subprocess, 'Popen', side_effect=AssertionError('fourth call')):
                result = jobs.run_codex_job(job, root=root, codex='unused')
            self.assertEqual(result['error_type'], 'generation_retry_exhausted')
            self.assertEqual(len(result['failed_attempts']), 3)

    def test_transport_schema_hash_and_nonconsecutive_failures_do_not_discard(self):
        for case in ('two', 'transport', 'schema', 'hash', 'gap', 'routing'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                job = self.job()
                if case == 'routing': job['key'] = 'routing-example'
                directory, digest = self.record(Path(tmp), job, 2 if case == 'two' else 3)
                path = directory / 'attempt-003.status.json'
                if case in ('transport', 'hash', 'schema'):
                    status = json.loads(path.read_text())
                    if case == 'transport': status['error'] = 'Codex exit status 1'
                    if case == 'hash': status['prompt_sha256'] = 'different'
                    if case == 'schema':
                        (directory / 'attempt-003.final.txt').write_text('{}')
                        status['error'] = 'missing list: plans'
                    jobs.atomic_json(path, status)
                if case == 'gap':
                    path.rename(directory / 'attempt-004.status.json')
                    (directory / 'attempt-003.final.txt').rename(directory / 'attempt-004.final.txt')
                self.assertIsNone(jobs.planning_json_exhaustion(job, directory, digest))

    def test_scheduler_continues_after_discard_and_resume_does_not_retry(self):
        accepted = {}; rejected = {}; visited = []
        with tempfile.TemporaryDirectory() as tmp:
            job = self.job(); directory, digest = self.record(Path(tmp), job)
            failure = jobs.planning_json_exhaustion(job, directory, digest)
            rows = [{'file_path': path} for path in ('a', 'b', 'c', 'later')]
            def refresh():
                queues = {kind: [] for kind in jobs.KINDS}
                queues['debug'] = [r for r in rows if r['file_path'] not in accepted and r['file_path'] not in rejected]
                return {'queues': queues, 'snapshot': None, 'fully_routed': True}
            def process(kind, batch, snapshot):
                visited.extend(r['file_path'] for r in batch)
                if batch[0]['file_path'] == 'a':
                    return planner.process_planning_batch((kind, batch, job, []), lambda _: failure)
                return {'accepted': [{'seed_file': 'later', 'task_type': kind}], 'rejected': {}}
            def persist(kind, outcome):
                self.assertNotIn('error', outcome)
                accepted.update({r['seed_file']: r for r in outcome['accepted']})
                rejected.update(outcome['rejected'])
            def run():
                return planner.dynamic_planning_scheduler(
                    refresh=refresh, process=process, persist=persist,
                    counts=lambda: Counter(r['task_type'] for r in accepted.values()),
                    control=lambda: {}, report=lambda _: None, target=4, workers=1, batch_size=3)
            self.assertEqual(run(), 'insufficient_candidates')
            self.assertEqual(visited, ['a', 'b', 'c', 'later'])
            self.assertEqual(set(rejected), {'a', 'b', 'c'})
            self.assertTrue(all(r['state'] == 'invalid_json_retry_exhausted' for r in rejected.values()))
            self.assertIn('later', accepted)
            run()
            self.assertEqual(visited, ['a', 'b', 'c', 'later'])

    def test_other_author_errors_still_fail(self):
        outcome = planner.process_planning_batch(('debug', [], self.job(), []),
                                                lambda _: {'error': 'connection failed'})
        self.assertEqual(outcome['error'], 'connection failed')
        self.assertEqual(outcome['stage'], 'author')


if __name__ == '__main__':
    unittest.main()
