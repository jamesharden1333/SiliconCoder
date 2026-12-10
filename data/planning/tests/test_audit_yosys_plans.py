import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from audit_yosys_plans import audit, audit_yosys_record


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.dataset = self.root / 'dataset'
        self.plan = {'task_id': 'yosys_debug_00001', 'seed_id': 'yosys_seed_00001',
                     'seed_file': 'a.cpp', 'software': 'yosys', 'task_type': 'debug'}
        (self.source / 'a.cpp').write_text('int a;\n')
        self.public = self.dataset / 'public' / self.plan['task_id']
        self.public.mkdir(parents=True)
        (self.public / 'task.json').write_text('{}')

    def run_audit(self, rows, **kw):
        # Isolate additional global/leakage rules from the existing full-record
        # validator; real Yosys pilot integration is run separately.
        with patch('audit_yosys_plans.audit_yosys_record', side_effect=lambda p,*a: p):
            return audit(rows, self.source, self.dataset, partial=True, **kw)

    def test_partial_and_final_quota(self):
        self.assertTrue(self.run_audit([self.plan])['audit_passed'])
        with patch('audit_yosys_plans.audit_yosys_record', return_value=self.plan):
            report = audit([self.plan], self.source, self.dataset)
        self.assertFalse(report['complete'])
        self.assertEqual(4, len(report['failures']))

    def test_duplicate_identifiers(self):
        for key in ('task_id', 'seed_id', 'seed_file'):
            other = dict(self.plan, task_id='other', seed_id='other', seed_file='b.cpp')
            other[key] = self.plan[key]
            (self.source / 'b.cpp').write_text('int b;\n')
            result = self.run_audit([self.plan, other])
            self.assertIn('duplicate ' + key, result['failures'][0]['error'])

    def test_same_content_different_path(self):
        (self.source / 'b.cpp').write_text('int a;\n')
        other = dict(self.plan, task_id='other', seed_id='other', seed_file='b.cpp')
        self.assertIn('duplicate source content', self.run_audit([self.plan, other])['failures'][0]['error'])

    def test_hash_and_unsafe_path(self):
        for updates, expected in [({'source_sha256': 'bad'}, 'hash mismatch'),
                                   ({'seed_file': '../outside'}, 'unsafe source path'),
                                   ({'software': 'slang'}, 'software must')]:
            result = self.run_audit([dict(self.plan, **updates)])
            self.assertIn(expected, result['failures'][0]['error'])

    def test_prose_gt_leak(self):
        plan = copy.deepcopy(self.plan)
        excerpt = ''.join(f'line{i};\n' for i in range(8))
        plan['ground_truth'] = {'correct_code_excerpt': excerpt}
        (self.public / 'task.json').write_text(json.dumps({'description': excerpt}))
        self.assertIn('GT excerpt', self.run_audit([plan])['failures'][0]['error'])

    def test_optional_review_states(self):
        plan = dict(self.plan, source_evidence_windows=[{'line_start': 1, 'line_end': 1}],
                    validation={'semantic_validation': 'not_run', 'behavioral_validation': 'not_run'},
                    validation_status='source_and_structure_checked; behavioral_and_semantic_validation_not_run')
        private = self.dataset / 'private' / (plan['task_id'] + '.json')
        private.parent.mkdir()
        def check(value):
            private.write_text(json.dumps(value))
            with patch('audit_yosys_plans.audit_record', return_value=value) as shared:
                result = audit_yosys_record(value, self.source, self.dataset)
                shared.assert_called_once_with(value, self.source, self.dataset, True)
                return result
        check(plan)
        bad = copy.deepcopy(plan)
        bad['validation']['semantic_validation'] = 'codex_reviewed_not_executed'
        with self.assertRaisesRegex(ValueError, 'inconsistent'):
            check(bad)
        bad = copy.deepcopy(plan)
        bad['validation_status'] = 'reviewed'
        with self.assertRaisesRegex(ValueError, 'inconsistent'):
            check(bad)
        bad = dict(plan, semantic_review=None)
        with self.assertRaises((ValueError, TypeError, AttributeError)):
            check(bad)
        reviewed = copy.deepcopy(plan)
        reviewed['semantic_review'] = {'approved': True, 'issues': [],
                                      'evidence_summary': 'Read target and callers', 'source': 'codex'}
        reviewed['validation']['semantic_validation'] = 'codex_reviewed_not_executed'
        reviewed['validation_status'] = 'source_and_structure_validated_codex_reviewed_not_executed'
        check(reviewed)
        reviewed['semantic_review']['issues'] = ['unresolved']
        with self.assertRaises(ValueError):
            check(reviewed)
        bad = copy.deepcopy(plan)
        bad['source_evidence_windows'] = []
        with self.assertRaisesRegex(ValueError, 'windows'):
            check(bad)

    def test_overflow(self):
        other = dict(self.plan, task_id='other', seed_id='other', seed_file='b.cpp')
        (self.source / 'b.cpp').write_text('int b;')
        result = self.run_audit([self.plan, other], quota=1)
        self.assertTrue(any(x['error'] == 'quota mismatch' for x in result['failures']))

if __name__ == '__main__':
    unittest.main()
