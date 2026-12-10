import copy
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from run_codex_batch_plans import partition_routing,validate_routing,run_codex_job
from run_task_plans import recover_routing_outputs

TAXONOMY=[{'cluster_id':'F001','cluster_name':'Fixture'}]
def rejected(path):
    return {'file_path':path,'cluster_id':'unassigned','cluster_name':'unassigned',
            'is_suitable':False,'selected_for_task':None,'quality':None,'task_selection_score':0,
            'reason':'Only declarations','selection_reason':'','filter_reasons':['Only declarations'],
            'routing_evidence':['Declarations at lines 1-5'],'suitable_task_types':[]}
def job(paths):
    return {'key':'routing-fixture','expected_paths':paths,'taxonomy':TAXONOMY,'response_key':'decisions'}

class RoutingPartialTests(unittest.TestCase):
    def test_rejection_needs_rejection_reason_but_not_selection(self):
        validate_routing(rejected('a'),TAXONOMY)
        row=rejected('a');row['reason']=' '
        with self.assertRaises(ValueError):validate_routing(row,TAXONOMY)
        row.update(is_suitable=True,cluster_id='F001',cluster_name='Fixture',selected_for_task='debug',reason='Real logic',task_selection_score=90)
        with self.assertRaisesRegex(ValueError,'selection reason'):validate_routing(row,TAXONOMY)

    def test_invalid_and_missing_records_do_not_discard_valid_peer(self):
        bad=rejected('b');bad['task_selection_score']=200
        valid,errors,unexpected=partition_routing({'decisions':[rejected('a'),bad,rejected('extra')]},job(['a','b','c']))
        self.assertEqual([r['file_path'] for r in valid],['a'])
        self.assertEqual(set(errors),{'b','c'});self.assertEqual(unexpected,['extra'])

    def test_duplicate_path_is_ambiguous_but_other_paths_survive(self):
        valid,errors,_=partition_routing({'decisions':[rejected('a'),rejected('a'),rejected('b')]},job(['a','b']))
        self.assertEqual([r['file_path'] for r in valid],['b']);self.assertEqual(errors,{'a':'duplicate records'})

    def test_recover_saved_output_without_model_and_require_matching_prompt(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);sources=[{'file_path':'a','source_sha256':'abc'},{'file_path':'b','source_sha256':'def'}]
            prompt='Fixture\nCANDIDATES:\n'+json.dumps(sources)
            digest=hashlib.sha256(prompt.encode()).hexdigest()
            directory=root/'jobs'/'routing-fixture'/digest[:16];directory.mkdir(parents=True)
            (directory/'prompt.txt').write_text(prompt)
            (directory/'attempt-001.status.json').write_text(json.dumps({'state':'failed','error':'missing routing reasons','prompt_sha256':digest}))
            bad=rejected('b');bad['task_selection_score']=200
            (directory/'attempt-001.final.txt').write_text(json.dumps({'decisions':[rejected('a'),bad]}))
            build=lambda *args:({**job(['a','b']),'prompt':prompt},[])
            rows={};self.assertEqual(recover_routing_outputs(root,sources,rows,build),1)
            self.assertEqual(set(rows),{'a'});self.assertTrue((root/'routing.jsonl').exists())
            mismatch=lambda *args:({**job(['a','b']),'prompt':prompt+'changed'},[])
            self.assertEqual(recover_routing_outputs(root,sources,{},mismatch),0)

    def test_partial_cache_preserves_good_peer_when_missing_record_exhausts(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);j={**job(['a','b']),'prompt':'fixture'}
            directory=root/'jobs'/j['key']/hashlib.sha256(b'fixture').hexdigest()[:16];directory.mkdir(parents=True)
            (directory/'result.json').write_text(json.dumps({'response':{'decisions':[rejected('a')]}}))
            result=run_codex_job(j,root=root,codex='/nonexistent')
            self.assertEqual(len(result['response']['decisions']),1)
            self.assertEqual(result['record_errors'],{'b':'generation retry limit reached'})
            self.assertTrue(result['discarded_invalid'])
            self.assertEqual(result['discarded_paths'], ['b'])
            self.assertEqual(result['failure_count'], 3)

class GenerationOnlyTests(unittest.TestCase):
    def test_author_output_keeps_constraints_but_skips_review(self):
        from run_task_plans import process_planning_batch
        row={'file_path':'a.py','source_sha256':'source','seed_id':'seed','source_index':1}
        packet={'seed_file':'a.py','seed':{'source_excerpt':{'segments':[]}}}
        author_job={'key':'planning-debug-fixture','response_key':'plans','expected_paths':['a.py']}
        calls=[]
        def run(job):
            calls.append(job)
            return {'key':job['key'],'engine':'fixture','prompt_sha256':'fixture','completed_at':0,'transport_status':'fixture',
                    'response':{'plans':[{'seed_file':'a.py','is_suitable':True,'verification':['one']} ]}}
        def forbidden(*args):raise AssertionError('Review must not run')
        def constraints(plan,source,**kwargs):
            self.assertFalse(kwargs['require_verification'])
            raise ValueError('invalid source location')
        result=process_planning_batch(('debug',[row],author_job,[packet]),run,generation_only=True,validate=constraints,review_prompt_builder=forbidden)
        self.assertEqual(len(calls),1);self.assertEqual(len(result['accepted']),0)
        self.assertEqual(result['rejected']['a.py']['reason'],'invalid source location')

    def test_recovers_content_rejected_by_old_gates(self):
        from run_task_plans import recover_generated_plans
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            (root/'rejected.jsonl').write_text(json.dumps({'raw_plan':{'seed_file':'a.py','task_type':'debug','is_suitable':True,'verification':[]},'reason':'old validation failure'})+'\n')
            sources=[{'file_path':'a.py','source_index':1,'seed_id':'s','source_sha256':'hash'}]
            accepted={}
            self.assertEqual(recover_generated_plans(root,sources,accepted,'klayout'),['a.py'])
            self.assertEqual(accepted['a.py']['validation_status'],'not_run; deferred_to_downstream')
            self.assertTrue((root/'generated.before-validation.jsonl').exists())
