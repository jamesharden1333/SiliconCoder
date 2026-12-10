import copy
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from run_task_plans import process_planning_batch
from source_first_v4 import check_metadata, routing_prompt
from bench_v3_adapter import enabled

class SourceFirstTests(unittest.TestCase):
    def setUp(self):
        env=patch.dict(os.environ,{'WORKFLOW_SOURCE_FIRST_V4':'1'})
        env.start();self.addCleanup(env.stop)
        self.source={'file_path':'a.cc','source_sha256':'a'*64,'seed_id':'seed_a','source_index':1}
        self.packet={'seed_file':'a.cc','seed':{'source_excerpt':{'segments':[{'line_start':1,'line_end':5}]}},'unresolved_direct_dependencies':[{'name':'a.h'}]}
        self.draft={'seed_file':'a.cc','task_type':'module_implementation','is_suitable':False,'planning_status':'pending_dependencies','title':'Address decoder','draft_task_description':'Implement observed address selection','observed_behavior':'Address dispatch','missing_dependencies':['a.h'],'next_steps':['Resolve interface later'],'bench_inspiration':{'relationship':'related_skill','rationale':'Address selection'}}
    def run_batch(self,plan):
        def run(job):
            response={'plans':[copy.deepcopy(plan)]}
            job['_response_check'](response)
            return dict(response=response,key='test',engine='codex',prompt_sha256='b'*64,completed_at='now',transport_status='complete')
        item=('module_implementation',[self.source],{'key':'test','response_key':'plans','expected_paths':['a.cc']},[self.packet])
        return process_planning_batch(item,run,software='systemc',generation_only=True,validate=lambda p,*a,**kw:p)
    def test_missing_header_draft_is_deferred_with_provenance(self):
        out=self.run_batch(self.draft)
        self.assertEqual(out['accepted'],[]);self.assertEqual(out['rejected'],{})
        p=out['pending_dependencies'][0]
        self.assertEqual(p['source_sha256'],self.source['source_sha256'])
        self.assertEqual(p['codex_provenance']['engine'],'codex')
        self.assertEqual(p['release_gate'],'blocked_dependencies')
    def test_complete_shape_with_unresolved_header_is_also_deferred(self):
        plan={**self.draft,'is_suitable':True,'planning_status':'ready','missing_dependencies':[],'verification':['normal','boundary','counterexample']}
        out=self.run_batch(plan)
        self.assertFalse(out['accepted']);self.assertEqual(len(out['pending_dependencies']),1)
    def test_ready_plan_without_missing_header_is_accepted(self):
        self.packet['unresolved_direct_dependencies']=[]
        plan={**self.draft,'is_suitable':True,'planning_status':'ready','missing_dependencies':[],'verification':['normal','boundary','counterexample']}
        out=self.run_batch(plan)
        self.assertEqual(len(out['accepted']),1);self.assertFalse(out['pending_dependencies'])
    def test_invalid_pending_draft_rejected_by_schema(self):
        with self.assertRaises(ValueError):check_metadata({**self.draft,'missing_dependencies':[]},self.packet)
    def test_resume_does_not_recover_raw_dependency_held_plan_as_accepted(self):
        import tempfile,json
        from run_task_plans import recover_generated_plans
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);job=root/'jobs/planning-module_implementation-a/hash/result.json'
            job.parent.mkdir(parents=True)
            job.write_text(json.dumps({'response':{'plans':[{**self.draft,'is_suitable':True}]}}))
            accepted={}
            self.assertEqual(recover_generated_plans(root,[self.source],accepted,'systemc'),[])
            self.assertFalse(accepted)

    def test_resume_skips_pending_seed_and_keeps_it_out_of_accepted(self):
        import tempfile,json
        import run_task_plans as runner
        from run_codex_batch_plans import write_rows
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);output=root/'output';output.mkdir()
            source={**self.source,'is_suitable':True,'selected_for_task':'module_implementation','cluster_id':'F1','cluster_name':'Logic'}
            for name in ('candidates','inventory'):write_rows(root/(name+'.jsonl'),[source])
            write_rows(output/'routing.jsonl',[source]);write_rows(output/'pending_dependencies.jsonl',[self.draft])
            (root/'taxonomy.json').write_text('[{"cluster_id":"F1","cluster_name":"Logic"}]')
            argv=['runner','--all-candidates','--generation-only','--skip-routing','--software','cocotb','--candidates',str(root/'candidates.jsonl'),'--inventory',str(root/'inventory.jsonl'),'--taxonomy',str(root/'taxonomy.json'),'--source-root',str(root),'--output',str(output)]
            with patch.object(sys,'argv',argv),patch.object(runner,'prepare_and_process_batch',side_effect=AssertionError('Pending seed rescheduled')):
                runner.main()
            report=json.loads((output/'progress.json').read_text())
            self.assertEqual(report['state'],'complete');self.assertEqual(report['pending_dependencies'],1)
            self.assertEqual(report['accepted_new'],0);self.assertEqual(report['rejected'],0)

    def test_source_first_disables_fixed_bench_adapter(self):
        with patch.dict(os.environ,{'WORKFLOW_BENCH_V3_ROOT':'old'}):self.assertFalse(enabled('systemc','module_implementation'))
        p=routing_prompt([{'file_path':'a.py','source':'def f(x): return x+1'}],[],'systemc')
        self.assertIn('a.py',p);self.assertIn('不得把SystemC目录所有文件当C++',p)
if __name__=='__main__':unittest.main()
