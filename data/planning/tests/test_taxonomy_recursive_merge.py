"""Recursive merges cap batch fan-in and preserve original proposal coverage."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'src'))
sys.path.insert(0,str(BASE/'src/workflow'))
import stages
import taxonomy_merge
from execution.invalid_generation_policy import InvalidGenerationDiscarded


class RecursiveTaxonomyTests(unittest.TestCase):
    def run_taxonomy(self, count, fail_intermediate=False, fail_at=None):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            source=root/'summaries.jsonl'
            stages.write_rows(source,[{'file_path':str(i),'function_summary':'logic'} for i in range(count)])
            w=SimpleNamespace(root=root,config={'taxonomy_batch_size':1,'workers':{'model':4},
                'software':{'name':'openroad'},'codex':'fixture','model_timeout':10},artifact=lambda *args:source)
            calls=[]
            def decision(w,key,prompt,paths,check):
                if key.startswith('taxonomy-batch-'):
                    clusters=[{'cluster_name':'A','scope':'A'},{'cluster_name':'B','scope':'B'}]
                else:
                    self.assertTrue(key.endswith('-catalog-v2'))
                    merge_key=key.removesuffix('-catalog-v2')
                    inputs=json.loads(prompt.rsplit('\n',1)[1])
                    calls.append((merge_key,len(inputs)))
                    if merge_key==fail_at or (fail_intermediate and merge_key=='taxonomy-merge-level-001-group-0000'):
                        raise InvalidGenerationDiscarded({'error':'invalid responses','discarded_invalid':True})
                    clusters=[{'cluster_name':'Merged','scope':'All logic'}]
                value={'file_path':key,'clusters':clusters}
                check(value)
                return [value]
            def assign(job, **kwargs):
                self.assertLessEqual(len(job['expected_paths']),50)
                return {'response':{'decisions':[{'file_path':p,'cluster_id':'M0000'} for p in job['expected_paths']]}}
            with patch.object(stages,'decision_call',side_effect=decision), \
                    patch.object(taxonomy_merge,'run_codex_job',side_effect=assign):
                result,_=stages.taxonomy(w)
            report=json.loads(Path(result['report']).read_text())
            taxonomy=json.loads(Path(result['taxonomy']).read_text())
            indices=[i for c in taxonomy if c['cluster_id']!='unassigned' for i in c['proposal_indices']]
            self.assertEqual(sorted(indices),list(range(count*2)))
            self.assertTrue(all(c['input_batches'] <= (10 if c['level']==1 else 2)
                                for c in report['merge_calls']))
            self.assertEqual(report['merge_batch_limits'], {'first_level':10,'later_levels':2})
            return calls,report

    def test_boundaries_and_multiple_levels(self):
        for count,expected_calls,levels in [(0,0,0),(1,1,1),(10,1,1),(11,2,2),(20,3,2),(21,4,3),(62,13,4),(93,19,5),(94,19,5),(101,20,5)]:
            with self.subTest(count=count):
                calls,report=self.run_taxonomy(count)
                self.assertEqual(len(calls),expected_calls)
                self.assertEqual(report['merge_levels'],levels)
                if calls:self.assertEqual(calls[-1][0],'taxonomy-merge')

    def test_ten_first_level_groups_are_merged_pairwise_at_every_later_level(self):
        for count in (93, 94):
            with self.subTest(count=count):
                _, report = self.run_taxonomy(count)
                by_level = {}
                for call in report['merge_calls']:
                    by_level.setdefault(call['level'], []).append(call)
                self.assertEqual([len(by_level[level]) for level in sorted(by_level)], [10,5,2,1,1])
                self.assertEqual([c['input_batches'] for c in by_level[1]], [10]*9+[count-90])
                self.assertTrue(all(c['input_batches']==2 for level,calls in by_level.items()
                                    if level>1 for c in calls))
                self.assertEqual(by_level[1][0]['key'], 'taxonomy-merge-level-001-group-0000')
                self.assertEqual(by_level[2][0]['key'], 'taxonomy-merge-level-002-group-0000')
                self.assertEqual(by_level[5][0]['key'], 'taxonomy-merge')

    def test_second_level_failure_preserves_coverage_and_continues_pairwise(self):
        _, report = self.run_taxonomy(94, fail_at='taxonomy-merge-level-002-group-0000')
        fallback = [c for c in report['merge_calls'] if c['fallback']]
        self.assertEqual(len(fallback), 1)
        self.assertEqual(fallback[0]['level'], 2)
        self.assertEqual(fallback[0]['input_batches'], 2)
        self.assertEqual(report['discarded_batches'], 0)
        self.assertFalse(report['merge_calls'][-1]['fallback'])

    def test_intermediate_fallback_continues_and_is_not_a_discarded_source_batch(self):
        calls,report=self.run_taxonomy(11,fail_intermediate=True)
        self.assertEqual(len(calls),2)
        self.assertEqual(report['discarded_batches'],0)
        self.assertEqual(report['discarded_responses'],1)
        self.assertTrue(report['merge_calls'][0]['fallback'])
        self.assertFalse(report['merge_calls'][-1]['fallback'])


if __name__=='__main__':unittest.main()
