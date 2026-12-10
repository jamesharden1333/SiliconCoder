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
from execution.invalid_generation_policy import run_with_invalid_limit, InvalidGenerationDiscarded
from run_codex_batch_plans import run_codex_job
from run_task_plans import process_planning_batch
import stages


class InvalidGenerationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.job = {'key':'taxonomy-test', 'prompt':'Return full JSON',
                    'expected_paths':['a'], 'response_key':'decisions'}
        self.bad = {'error':'Expecting comma at end of JSON', 'invalid_response':True}

    def test_three_invalid_responses_skip_and_remain_skipped_on_resume(self):
        calls=[]
        def invoke(job):
            calls.append(job)
            return dict(self.bad)
        result=run_with_invalid_limit(self.job,invoke,self.root,3)
        self.assertTrue(result['discarded_invalid'])
        self.assertEqual(len(calls),3)
        self.assertIn('全部括号闭合',calls[1]['prompt'])
        ledger=json.loads(Path(result['policy_log']).read_text())
        self.assertEqual(ledger['consecutive_invalid'],3)
        again=run_with_invalid_limit(self.job,lambda job:self.fail('Retried a discarded job'),self.root,3)
        self.assertTrue(again['discarded_invalid'])

    def test_mixed_failures_share_one_three_attempt_budget(self):
        sequence=iter([self.bad,{'error':'stream disconnected'},self.bad,self.bad,
                       {'response':{'decisions':[{'file_path':'a'}]}}])
        calls=[]
        def invoke(job):
            calls.append(job)
            return dict(next(sequence))
        result=run_with_invalid_limit(self.job,invoke,self.root,3)
        self.assertTrue(result['discarded_invalid'])
        self.assertEqual(result['key'],self.job['key'])
        self.assertEqual(len(calls),3)
        self.assertIn('stream disconnected', calls[2]['prompt'])

    def test_three_network_errors_discard_task_without_nested_budget(self):
        calls=[]
        def invoke(job):calls.append(job);return {'error':'timeout'}
        result=run_with_invalid_limit(self.job,invoke,self.root,3,transport_retries=1)
        self.assertEqual(len(calls),3)
        self.assertTrue(result['discarded_invalid'])

    def test_real_executor_writes_three_failures_and_never_repairs_json(self):
        cli=self.root/'fake-codex'
        cli.write_text('#!'+sys.executable+'\n'+
            'import sys\nfrom pathlib import Path\n'+
            'sys.stdin.read()\n'+
            'p=Path(sys.argv[sys.argv.index("--output-last-message")+1])\n'+
            'p.write_text(\'{"decisions":[{\')\n')
        cli.chmod(0o700)
        job={**self.job,'cwd':str(self.root),'invalid_generation_limit':3}
        result=run_codex_job(job,root=self.root/'outputs',codex=str(cli),timeout=10)
        self.assertTrue(result['discarded_invalid'])
        self.assertEqual(len(list((self.root/'outputs/jobs').glob('*/*/attempt-*.status.json'))),3)
        self.assertEqual(list((self.root/'outputs/jobs').glob('*/*/result.json')),[])

    def test_taxonomy_discards_bad_batch_and_merge_but_keeps_good_evidence(self):
        source=self.root/'summaries.jsonl'
        source.write_text('\n'.join(json.dumps({'file_path':p,'function_summary':p}) for p in ['a','b'])+'\n')
        w=SimpleNamespace(root=self.root,config={'taxonomy_batch_size':1,'workers':{'model':2},
            'software':{'name':'openroad'}},artifact=lambda *args:source)
        def decision(w,key,prompt,paths,check):
            if key in ('taxonomy-batch-0000','taxonomy-merge-catalog-v2'):
                raise InvalidGenerationDiscarded({'error':'three invalid responses','discarded_invalid':True,
                    'invalid_count':3,'policy_log':'fixture-policy.json'})
            result={'file_path':key,'clusters':[{'cluster_name':'Good logic','scope':'Valid source evidence'}]}
            check(result)
            return [result]
        with patch.object(stages,'decision_call',side_effect=decision):
            result,_=stages.taxonomy(w)
        categories=json.loads(Path(result['taxonomy']).read_text())
        self.assertEqual(categories[0]['cluster_name'],'Good logic')
        self.assertEqual(categories[0]['proposal_indices'],[0])
        report=json.loads(Path(result['report']).read_text())
        self.assertEqual(report['discarded_batches'],1)
        self.assertEqual(report['source_summaries_retained'],2)
        self.assertEqual(len(source.read_text().splitlines()),2)

    def test_invalid_planning_batch_becomes_per_seed_rejections(self):
        batch=[{'file_path':'a'},{'file_path':'b'}]
        rejected={'error':'three invalid responses','discarded_invalid':True,'invalid_count':3,'policy_log':'policy.json'}
        result=process_planning_batch(('debug',batch,{},[]),lambda job:rejected)
        self.assertEqual(set(result['rejected']),{'a','b'})
        self.assertNotIn('error',result)
        self.assertEqual(result['rejected']['a']['state'],'invalid_generation_discarded')

    def test_routing_discard_is_terminal_and_does_not_block_coverage(self):
        import run_task_plans as runner
        from run_codex_batch_plans import write_rows
        candidates=[{'file_path':p,'source_sha256':p} for p in ['a.py','b.py']]
        for name in ('candidates','inventory'):
            write_rows(self.root/(name+'.jsonl'),candidates)
        taxonomy=self.root/'taxonomy.json'
        taxonomy.write_text('[{"cluster_id":"F001","cluster_name":"Logic"}]')
        output=self.root/'output'
        output.mkdir()
        control=output/'control.json'
        control.write_text(json.dumps({'routing_workers':40,'planning_workers':40}))
        argv=['runner','--all-candidates','--routing-only','--generation-only','--software','openroad',
              '--candidates',str(self.root/'candidates.jsonl'),'--inventory',str(self.root/'inventory.jsonl'),
              '--taxonomy',str(taxonomy),'--source-root',str(self.root),'--output',str(output)]
        calls=[]
        def execute(jobs,args):
            self.assertEqual(args.control_file,control)
            self.assertEqual(json.loads(args.control_file.read_text())['routing_workers'],40)
            for job in jobs:
                calls.append(job)
                yield {'key':job['key'],'error':'three invalid responses','discarded_invalid':True,
                       'invalid_count':3,'policy_log':'fixture-policy.json'}
        with patch.object(sys,'argv',argv),patch.object(runner,'build_routing_prompt',return_value='fixture'), patch.object(runner,'recover_routing_outputs',return_value=0),patch.object(runner,'execute_jobs',side_effect=execute):
            runner.main()
        rows=[json.loads(line) for line in (output/'routing.jsonl').read_text().splitlines()]
        self.assertEqual(len(rows),2)
        self.assertTrue(all(row['review_status']=='invalid_generation_discarded' for row in rows))
        self.assertTrue(all(row['is_suitable'] is False for row in rows))
        self.assertEqual(json.loads((output/'progress.json').read_text())['state'],'routing_complete')
        self.assertEqual(len(calls),1)


if __name__ == '__main__':
    unittest.main()
