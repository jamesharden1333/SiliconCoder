"""Exercise real retry/cache logic with fixture responses, never a live model."""
from contextlib import contextmanager
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE/'src'))
sys.path.insert(0, str(BASE/'src/workflow'))
import run_codex_batch_plans as jobs
import taxonomy_merge as merge


class TaxonomyAssignmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.w = SimpleNamespace(root=self.root, config={
            'software': {'name':'openroad'}, 'codex':'fixture', 'model_timeout':10})
        self.catalog = [{'cluster_id':'M0000','cluster_name':'Unified','scope':'Unified scope'},
                        {'cluster_id':'M0001','cluster_name':'Unused','scope':'Unused scope'}]
        self.inputs = [{'cluster_name':f'Original {i}','scope':f'Scope {i}',
                        'proposal_indices':[100+i]} for i in range(3)]

    @staticmethod
    def response(*indices):
        return json.dumps({'decisions':[{'file_path':str(i),'cluster_id':'M0000'} for i in indices]})

    @contextmanager
    def executor(self, responses):
        remaining, prompts = iter(responses), []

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
                    Path(command[command.index('--output-last-message')+1]).write_text(response)

            def poll(self):
                return self.returncode

        with patch.object(jobs.subprocess,'Popen',side_effect=Process) as launch, \
                patch.object(jobs,'transport_overrides',return_value=([],None)), \
                patch.object(jobs.time,'sleep'):
            yield launch, prompts

    def run_assignment(self):
        return merge.assign_proposals(self.w,'taxonomy-merge-test',self.catalog,self.inputs)

    @staticmethod
    def payload(prompt):
        # Feedback follows the one-line request payload on later attempts.
        return next(json.loads(line) for line in prompt.splitlines() if line.startswith('{"catalog":'))

    def test_missing_duplicate_and_invalid_id_retry_only_unresolved(self):
        first=json.dumps({'decisions':[
            {'file_path':'0','cluster_id':'M0000'},
            {'file_path':'1','cluster_id':'M0000'},
            {'file_path':'1','cluster_id':'M0001'},
            {'file_path':'2','cluster_id':'unknown'}]})
        with self.executor([first,self.response(1),self.response(2)]) as (launch,prompts):
            output,discarded,reports=self.run_assignment()
        self.assertEqual(launch.call_count,3)
        self.assertEqual([[r['file_path'] for r in self.payload(p)['inputs']] for p in prompts],
                         [['0','1','2'],['1','2'],['2']])
        self.assertIn('duplicate proposal index',prompts[1])
        self.assertIn('unknown or invalid cluster_id',prompts[1])
        self.assertIn('missing proposal index',prompts[2])
        self.assertEqual(output,[{'cluster_name':'Unified','scope':'Unified scope','proposal_indices':[0,1,2]}])
        self.assertFalse(discarded)
        self.assertEqual(reports[0]['assigned_categories'],3)
        # Complete resume restores peers, not merely the final narrowed response.
        with self.executor([]) as (launch,_):
            self.assertEqual(self.run_assignment(),(output,discarded,reports))
            launch.assert_not_called()

    def test_parse_transport_and_coverage_share_three_attempts_then_fallback(self):
        with self.executor(['{"decisions":[', (1,None), self.response(0)]) as (launch,prompts):
            output,discarded,reports=self.run_assignment()
        self.assertEqual(launch.call_count,3)
        self.assertIn('json_parse',prompts[1])
        self.assertIn('Codex exit status 1',prompts[2])
        self.assertEqual([c['proposal_indices'] for c in output],[[0],[1],[2]])
        self.assertEqual([c['cluster_name'] for c in output],['Unified','Original 1','Original 2'])
        self.assertEqual(discarded[0]['unresolved_indices'],[1,2])
        self.assertEqual(discarded[0]['failure_count'],3)
        self.assertEqual(reports[0]['fallback_categories'],2)
        with self.executor([]) as (launch,_):
            again=self.run_assignment()
            self.assertEqual(again[0],output)
            launch.assert_not_called()

    def test_all_invalid_preserves_every_input_and_does_not_invent_assignments(self):
        with self.executor(['bad','bad','bad']):
            output,discarded,_=self.run_assignment()
        self.assertEqual([c['cluster_name'] for c in output],[c['cluster_name'] for c in self.inputs])
        self.assertEqual(discarded[0]['unresolved_indices'],[0,1,2])

    def test_fifty_entry_boundaries_and_continuation_after_exhaustion(self):
        self.inputs=[{'cluster_name':f'Input {i}','scope':'scope'} for i in range(101)]
        with self.executor(['bad','bad','bad',self.response(*range(50,100)),self.response(100)]) as (launch,prompts):
            output,discarded,reports=self.run_assignment()
        self.assertEqual(launch.call_count,5)
        self.assertEqual([len(self.payload(p)['inputs']) for p in prompts],[50,50,50,50,1])
        self.assertEqual(sorted(i for c in output for i in c['proposal_indices']),list(range(101)))
        self.assertEqual(len(discarded),1)
        self.assertEqual([r['fallback_categories'] for r in reports],[50,0,0])

    def test_resume_after_interruption_keeps_partial_records_and_budget(self):
        job=merge.assignment_job(self.w,'assignment-interrupt',self.catalog,self.inputs,range(3))
        invoke=jobs._run_codex_job
        count=0
        def backend(current, **kwargs):
            nonlocal count
            count+=1
            if count==2:
                return {'error':'interrupted_before_start'}
            return invoke(current,**kwargs)
        with self.executor([self.response(0)]),patch.object(jobs,'_run_codex_job',side_effect=backend):
            result=jobs.run_codex_job(job,root=self.root/'semantic',codex='fixture')
        self.assertNotIn('discarded_invalid',result)
        state=json.loads(Path(result['policy_log']).read_text())
        self.assertEqual(state['failure_count'],1)
        with self.executor([self.response(1,2)]) as (launch,prompts):
            result=jobs.run_codex_job(job,root=self.root/'semantic',codex='fixture')
        self.assertEqual(launch.call_count,1)
        self.assertEqual([r['file_path'] for r in self.payload(prompts[0])['inputs']],['1','2'])
        self.assertEqual([r['file_path'] for r in result['response']['decisions']],['0','1','2'])

    def test_catalog_change_uses_new_cache_and_revalidates_ids(self):
        with self.executor([self.response(0,1,2)]):
            self.run_assignment()
        self.catalog[0]['scope']='Changed boundary'
        with self.executor([self.response(0,1,2)]) as (launch,_):
            self.run_assignment()
        self.assertEqual(launch.call_count,1)

    def test_resume_after_two_empty_responses_does_not_spend_budget_on_cached_failure(self):
        job=merge.assignment_job(self.w,'assignment-empty-resume',self.catalog,self.inputs,range(3))
        invoke=jobs._run_codex_job
        count=0
        def backend(current, **kwargs):
            nonlocal count
            count+=1
            if count==3:
                return {'error':'interrupted_before_start'}
            return invoke(current,**kwargs)
        with self.executor([self.response(),self.response()]), \
                patch.object(jobs,'_run_codex_job',side_effect=backend):
            result=jobs.run_codex_job(job,root=self.root/'semantic',codex='fixture')
        state=json.loads(Path(result['policy_log']).read_text())
        self.assertEqual(state['failure_count'],2)
        with self.executor([self.response(0,1,2)]) as (launch,_):
            result=jobs.run_codex_job(job,root=self.root/'semantic',codex='fixture')
        self.assertEqual(launch.call_count,1)
        self.assertNotIn('discarded_invalid',result)
        self.assertEqual(len(result['response']['decisions']),3)

    def test_partition_rejects_ambiguous_records_and_ignores_foreign_ids(self):
        job=merge.assignment_job(self.w,'fixture',self.catalog,self.inputs,range(3))
        accepted,errors,unexpected=merge.partition_assignments({'decisions':[
            {'file_path':'0','cluster_id':'M0000'},
            {'file_path':'1','cluster_id':True},
            {'file_path':'2','cluster_id':['M0000']},
            {'file_path':'foreign','cluster_id':'M0000'},
            {'file_path':0,'cluster_id':'M0000'}]},job)
        self.assertEqual([r['file_path'] for r in accepted],['0'])
        self.assertEqual(set(errors),{'1','2'})
        self.assertEqual(unexpected,['foreign',0])

    def test_legacy_cache_requires_full_coverage_and_matching_prompt_hash(self):
        key,prompt='taxonomy-merge','legacy prompt'
        digest=hashlib.sha256(prompt.encode()).hexdigest()
        path=self.root/'semantic/jobs'/f'{key}-schema0'/digest[:16]/'result.json'
        clusters=[{'cluster_name':'Old','scope':'Old scope','proposal_indices':[0,1,2]}]
        cached={'prompt_sha256':digest,'response':{'decisions':[{'file_path':key,'clusters':clusters}]}}
        jobs.atomic_json(path,cached)
        self.assertEqual(merge.legacy_cached_merge(self.w,key,prompt,3),clusters)
        clusters[0]['proposal_indices']=[0,1,1]
        jobs.atomic_json(path,cached)
        self.assertIsNone(merge.legacy_cached_merge(self.w,key,prompt,3))
        with self.assertRaisesRegex(ValueError,'missing_indices.*2.*duplicate_indices.*1'):
            merge.check_legacy_merge({'clusters':clusters},3)
        self.assertIsNone(merge.legacy_cached_merge(self.w,key,prompt+'changed',3))


if __name__=='__main__':
    unittest.main()
