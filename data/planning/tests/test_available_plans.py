"""Available-source mode must finish without invented quotas or replacement seeds."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE/'src'))
sys.path.insert(0, str(BASE/'src/workflow'))
import run_task_plans as runner
import config
import stages
from engine import Workflow, workflow_stages
from run_codex_batch_plans import write_rows


class AvailableTests(unittest.TestCase):
    def test_balance_available_preserves_accepted_and_approved_types(self):
        import copy
        rows=[{'file_path':'done','is_suitable':True,'selected_for_task':'code_completion',
               'suitable_task_types':['debug','code_completion']},
              {'file_path':'single','is_suitable':True,'selected_for_task':'code_completion',
               'suitable_task_types':['code_completion']},
              {'file_path':'flex','is_suitable':True,'selected_for_task':'code_completion',
               'suitable_task_types':['debug','code_completion']},
              {'file_path':'rejected','is_suitable':True,'selected_for_task':'debug'}]
        original=copy.deepcopy(rows[0])
        assigned=runner.balance_routing_assignments(rows,{'code_completion':100},None,
                                                   excluded_paths={'done'},rejected_paths={'rejected'})
        self.assertEqual(rows[0],original)
        self.assertEqual(rows[1]['selected_for_task'],'code_completion')
        self.assertEqual(rows[2]['selected_for_task'],'debug')
        self.assertEqual(sum(assigned.values()),2)
        self.assertEqual(rows[3]['quota_assignment_excluded'],'rejected_source')

    def test_plan_only_workflow_omits_validation_and_quality_stages(self):
        profile=config.load_config(BASE/'configs/software/opentitan.json')
        self.assertIsNone(profile['targets'])
        active=workflow_stages(profile)
        self.assertNotIn('quality_loop',active)
        self.assertNotIn('audit',active)
        self.assertNotIn('behavioral_validation',active)
        visited=[]
        with tempfile.TemporaryDirectory() as tmp:
            profile['run_root']=tmp
            def handler(w):
                visited.append(w.current_stage)
                return {'status':'completed'},[]
            self.assertEqual(Workflow(profile).run({s:handler for s in active}),0)
        self.assertEqual(visited,list(active))

    def test_all_candidates_keeps_model_type_and_accepts_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); output=root/'output'; output.mkdir()
            candidates=[{'file_path':f'{i}.py','source_sha256':str(i),'is_suitable':True,
                         'selected_for_task':'debug','cluster_id':'F001','cluster_name':'Logic'} for i in range(3)]
            for name in ('candidates','inventory'):
                write_rows(root/(name+'.jsonl'), candidates)
            write_rows(output/'routing.jsonl', candidates)
            (root/'taxonomy.json').write_text('[{"cluster_id":"F001","cluster_name":"Logic"}]')
            argv=['runner','--all-candidates','--generation-only','--skip-routing','--software','cocotb',
                  '--candidates',str(root/'candidates.jsonl'),'--inventory',str(root/'inventory.jsonl'),
                  '--taxonomy',str(root/'taxonomy.json'),'--source-root',str(root),'--output',str(output)]
            visited=[]
            def process(kind,batch,*args,**kwargs):
                visited.extend((kind,r['file_path']) for r in batch)
                return {'accepted':[{'seed_file':r['file_path'],'task_type':kind,'task_id':r['file_path']} for r in batch if r['file_path']!='2.py'],
                        'rejected':{r['file_path']:{'seed_file':r['file_path'],'task_type':kind,'state':'constraint_rejected'} for r in batch if r['file_path']=='2.py'}}
            with patch.object(sys,'argv',argv), patch.object(runner,'prepare_and_process_batch',process):
                runner.main()
            self.assertEqual(sorted(visited), [('debug',f'{i}.py') for i in range(3)])
            report=json.loads((output/'progress.json').read_text())
            self.assertEqual(report['state'],'complete')
            self.assertIsNone(report['target_counts'])
            self.assertEqual(report['accepted_new'],2)
            self.assertEqual(report['rejected'],1)

    def test_existing_summaries_only_never_calls_summarizer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cache=root/'cached.jsonl'; selected=root/'selected.jsonl'
            records=[{'file_path':f'{i}.py','source_sha256':str(i),'function_summary':'Behavior','summary_model':'kimi-k3'} for i in range(2)]
            write_rows(cache,records); write_rows(selected,records[:1])
            w=Workflow({'run_root':str(root/'run'),'existing_summaries_only':True,
                        'software':{'summary_cache':str(cache)},'summary_config':str(BASE/'config.summary-generation.json')})
            w.root.mkdir(); w.state={'stages':{'filter_review':{'result':{'eligible':str(selected),'duplicates':'unused'}}}}
            with patch.dict('os.environ', {'SUMMARY_MODEL':'kimi-k3'}), patch.object(w,'command',side_effect=AssertionError('Unexpected summary generation')):
                result,_=stages.summaries(w)
            self.assertEqual(stages.rows(result['summaries']),records[:1])
            self.assertEqual(stages.rows(cache),records)

    def test_existing_summaries_rejects_changed_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); cache=root/'cached.jsonl'; selected=root/'selected.jsonl'
            write_rows(cache,[{'file_path':'a.py','source_sha256':'old','function_summary':'Behavior','summary_model':'kimi-k3'}])
            write_rows(selected,[{'file_path':'a.py','source_sha256':'new'}])
            w=Workflow({'run_root':str(root/'run'),'existing_summaries_only':True,
                        'software':{'summary_cache':str(cache)},'summary_config':str(BASE/'config.summary-generation.json')})
            w.root.mkdir(); w.state={'stages':{'filter_review':{'result':{'eligible':str(selected),'duplicates':'unused'}}}}
            with patch.dict('os.environ', {'SUMMARY_MODEL':'kimi-k3'}), self.assertRaisesRegex(ValueError,'Invalid summary'):
                stages.summaries(w)

    def test_available_finalize_counts_processed_not_quotas(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); (root/'planning').mkdir()
            write_rows(root/'plans.jsonl',[{'task_type':'debug'}])
            (root/'planning/progress.json').write_text('{"state":"complete"}')
            w=Workflow({'run_root':str(root),'selection_mode':'available','targets':None,
                        'deliverable':'plans','software':{'name':'cocotb'}})
            w.state={'stages':{name:{'result':result} for name,result in {
                'export':{'plans':str(root/'plans.jsonl'),'dataset':str(root)},
                'behavioral_validation':{'status':'not_run'},'audit':{'report':str(root/'audit.json')},
                'summaries':{'count':3},'usage_report':{'report':str(root/'usage.json')}
            }.items()}}
            del w.state['stages']['audit']
            del w.state['stages']['behavioral_validation']
            result,_=stages.finalize(w)
            self.assertEqual(result['status'],'completed')
            report=json.loads((root/'final_report.json').read_text())
            self.assertEqual(report['deficit'],{})
            self.assertIsNone(report['targets'])

    def test_available_profile_has_no_fixed_targets(self):
        profile=config.load_config(BASE/'configs/software/cocotb.json')
        self.assertIsNone(profile['targets'])
        self.assertEqual(profile['selection_mode'],'available')
        self.assertFalse(profile.get('existing_summaries_only', False))

if __name__=='__main__': unittest.main()
