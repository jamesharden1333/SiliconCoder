"""Workflow control-plane tests. Model outputs are explicit fixtures, never live calls."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'src/workflow'))
sys.path.insert(0,str(BASE/'src'))
import config as workflow_config
from engine import Workflow, STAGES, verify_checkpoint
import stages
from run_codex_batch_plans import write_rows, atomic_json, KINDS
from software_context import SOFTWARE_DEBUG_PRESETS


def fixtures(root, software='klayout'):
    result=[]
    paths=[f'repo/{kind}.py' for kind in KINDS]
    for i,path in enumerate(paths):
        p=root/path;p.parent.mkdir(parents=True,exist_ok=True)
        p.write_text('def calculate(value):\n'+''.join(f'    value += {i*30+n}\n' for n in range(1,22))+'    return value\n')
    for i,(kind,path) in enumerate(zip(KINDS,paths)):
        source=(root/path).read_text();digest=hashlib.sha256(source.encode()).hexdigest()
        plan={'task_id':software+'_'+kind+'_0000'+str(i),'software':software,'seed_id':f'seed_{i}',
              'seed_file':path,'source_sha256':digest,'task_type':kind,'title':'Fixture task',
              'task_description':'Restore fixture behavior.','expected_behavior':'Returns the specified value.',
              'is_suitable':True,'unsuitable_reason':None,'difficulty':'hard' if kind=='feature_implementation' else 'medium',
              'verification':['check input','check output','check boundary','check restoration','check integration'],
              'constraints':['Preserve the signature'],'focus_symbols':[{'kind':'function','name':'calculate','declaration_line':1}],
              'target_scope':'calculate','source_evidence_windows':[{'line_start':1,'line_end':23}],
              'semantic_review':{'approved':True,'issues':[],'evidence_summary':'Explicit test fixture review','source':'mock_test_only'}}
        gt={'source_file':path,'source_sha256':digest,'verification_oracle':'Restore fixture and check output.'}
        if kind=='debug':
            family,subtype=SOFTWARE_DEBUG_PRESETS[software][0]['candidate_types'][0].split('/')
            plan.update(bug_count=1,debug_family=family,debug_families=[family],debug_subtype=subtype,debug_subtypes=[subtype],mutation_strategy='Modify one constant')
            gt.update(bug_count=1,mutations=[{'family':family,'subtype':subtype,'line_start':2,'line_end':2,'old':'1','new':'2','mutation_description':'Change increment','correct_behavior':'Original increment','observable_failure':'Wrong output'}])
        elif kind=='code_completion':
            plan['completion_strategy']='Remove a contiguous body fragment'
            gt.update(line_start=2,line_end=10,answer_type='contiguous_code_completion',blank_replacement='    pass # TODO\n')
        elif kind=='module_implementation':
            plan['implementation_strategy']='Restore calculation'
            plan['scaffold_contract']={'remove_body_line_start':2,'remove_body_line_end':23,'preserve':'function signature'}
            gt.update(line_start=1,line_end=23,answer_type='complete_symbol_implementation',target_symbol={'kind':'function','name':'calculate'})
        else:
            plan.pop('source_evidence_windows')
            plan['focus_symbols']=[{'kind':'function','name':'calculate','responsibility':'Process input'}]
            plan.update(feature_scope='Fixture integration',implementation_strategy='Combine verified capabilities',coherence_rationale='Fixture capabilities compose')
            plan['learning_summary']={k:['Fixture evidence'] for k in ('shared_capabilities','complementary_capabilities','interface_patterns','edge_cases','verification_ideas')}
            materials=[]
            for j,material in enumerate([path,paths[0],paths[1]],1):
                materials.append({'material_id':f'material_{j}','file_path':material,'source_sha256':hashlib.sha256((root/material).read_bytes()).hexdigest(),'function_summary':'Fixture numeric logic','cluster_id':'F001','cluster_name':'Numeric processing','relation_to_anchor':'anchor' if j==1 else 'same_class'})
            plan['retrieval_materials']=materials
            plan['material_learnings']=[{'material_id':m['material_id'],'observed_capability':'Fixture computation','influence_on_task':'Fixture composition','boundary_or_failure':'Fixture boundary'} for m in materials]
        if kind!='feature_implementation':plan['ground_truth']=gt
        result.append(plan)
    return result


class WorkflowTests(unittest.TestCase):
    def test_oversized_sources_skip_models_and_resume_old_inventory(self):
        from prepare_summary_sources import classify
        classified=classify('large.v',b'\xff'*2_000_001)
        self.assertEqual(classified['bucket'],'excluded')
        self.assertEqual(classified['category'],'oversized')
        w=Workflow(self.config);w.root.mkdir()
        inventory=w.root/'input.jsonl'
        records=[{'file_path':'large.v','bucket':'review','category':'oversized',
                  'summary_eligible':False,'source_bytes':2_000_001,'source_sha256':'large'},
                 {'file_path':'small.v','bucket':'eligible','category':'rtl_module',
                  'summary_eligible':True,'source_sha256':'small'}]
        write_rows(inventory,records)
        w.state={'stages':{'source_filter':{'result':{'inventory':str(inventory),'source_root':str(self.source)}}}}
        with patch.object(stages,'decision_call',side_effect=AssertionError('Large file reached model')):
            result,_=stages.filter_review(w)
        self.assertEqual([r['file_path'] for r in stages.rows(result['eligible'])],['small.v'])
        large=stages.rows(result['inventory'])[0]
        self.assertEqual(large['bucket'],'excluded')
        self.assertEqual(large['source_bytes'],2_000_001)
        self.assertIn('skipped',large['reason'])
        self.assertEqual(stages.rows(inventory),records)

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.source=self.root/'source';self.source.mkdir()
        self.plans=fixtures(self.source)
        self.config=json.loads((BASE/'configs/workflow.defaults.json').read_text())
        self.config.update(run_root=str(self.root/'run'),minimum_code_lines=1,selection_mode='quota')
        self.config['targets']={k:1 for k in KINDS}
        self.config['software']={'name':'klayout','source_root':str(self.source)}
        self.config['summary_config']=str(BASE/'config.summary-generation.json')

    def test_engine_failure_resume_and_output_integrity(self):
        calls=[];fail=[True]
        def handler(w):
            calls.append(w.current_stage)
            if w.current_stage=='summaries' and fail[0]:raise RuntimeError('temporary failure')
            path=w.root/(w.current_stage+'.json');atomic_json(path,{'stage':w.current_stage})
            return {'status':'completed'},[path]
        handlers={s:handler for s in STAGES}
        with self.assertRaisesRegex(RuntimeError,'temporary failure'):Workflow(self.config).run(handlers)
        fail[0]=False
        self.assertEqual(Workflow(self.config).run(handlers),0)
        self.assertEqual(calls.count('preflight'),1)
        self.assertEqual(calls.count('summaries'),2)
        (self.root/'run/preflight.json').write_text('changed')
        with self.assertRaisesRegex(ValueError,'artifact changed'):Workflow(self.config).run(handlers)

    def test_config_change_requires_new_run(self):
        def handler(w):return {},[]
        Workflow(self.config).run({s:handler for s in STAGES},until='preflight')
        self.config['workers']['model']=3
        with self.assertRaisesRegex(ValueError,'Configuration changed'):Workflow(self.config).run({s:handler for s in STAGES})

    def test_export_checkpoint_checks_payload_not_only_manifest(self):
        dataset=self.root/'delivery';dataset.mkdir();(dataset/'task.json').write_text('{}')
        manifest=dataset/'manifest.json';atomic_json(manifest,{'files':{'task.json':stages.sha(dataset/'task.json')}})
        record={'result':{'dataset':str(dataset),'manifest':str(manifest)}}
        verify_checkpoint('export',record)
        (dataset/'task.json').write_text('{"changed":true}')
        with self.assertRaisesRegex(ValueError,'dataset changed'):verify_checkpoint('export',record)

    def test_software_profile_only_switch_and_unknown_registration(self):
        for name in ('klayout','yosys'):
            c=workflow_config.load_config(BASE/f'configs/software/{name}.json')
            self.assertEqual(c['software']['name'],name)
            self.assertIn(name,c['run_root'])
        profile=self.root/'new.json'
        c=copy.deepcopy(self.config)
        c['software']={'name':'fixturetool','source_root':str(self.source),'background':'A fixture tool','debug_presets':[{'name':'fixture','invariant':'Preserve arithmetic','candidate_types':['data_computation/wrong_operator']}]}
        profile.write_text(json.dumps(c));loaded=workflow_config.load_config(profile)
        self.assertEqual(loaded['software']['name'],'fixturetool')

    def test_removed_execution_options_cannot_enable_stages(self):
        c=copy.deepcopy(self.config)
        c.update(deliverable='executable_tasks', semantic_review=True, quality_rounds=9,
                 plan_generation_only=False)
        c['software']['behavioral_validation_command']=['must-not-run']
        path=self.root/'profile.json';path.write_text(json.dumps(c))
        loaded=workflow_config.load_config(path)
        for key in ('deliverable','semantic_review','quality_rounds','plan_generation_only'):
            self.assertNotIn(key,loaded)
        self.assertNotIn('behavioral_validation_command',loaded['software'])
        for name in ('quality_loop','audit','behavioral_validation'):
            self.assertNotIn(name,STAGES)
            self.assertFalse(hasattr(stages,name))

    def test_external_context_keeps_domain_information_out_of_run_config(self):
        context=self.root/'context.json'
        context.write_text(json.dumps({
            'name':'external_fixture', 'source_root':str(self.source),
            'background':'Independent fixture domain',
            'debug_presets':[{'name':'arithmetic','invariant':'Preserve arithmetic',
                              'candidate_types':['data_computation/wrong_operator']}]}))
        path=self.root/'run.json'
        path.write_text(json.dumps({
            'extends':str(BASE/'configs/workflow.defaults.json'),
            'context_profile':'context.json', 'run_root':str(self.root/'new-run')}))
        loaded=workflow_config.load_config(path)
        self.assertEqual(loaded['software']['name'],'external_fixture')
        self.assertEqual(loaded['selection_mode'],'available')
        self.assertIsNone(loaded['targets'])
        self.assertEqual(set(stages.HANDLERS),set(STAGES))

    def test_end_to_end_all_stages_with_model_fixtures(self):
        # Execute real filtering, inventory, Plan export, and stage persistence.
        # External model calls are fixtures, so this is not live semantic validation.
        real_command=Workflow.command
        def command(w,argv,**kwargs):
            argv=[str(x) for x in argv]
            if any(x.endswith('summarize_code.py') for x in argv):
                src=w.artifact('source_filter','source_root');out=Path(argv[argv.index('--output')+1])
                selected=stages.rows(w.artifact('filter_review','eligible'))
                write_rows(out,[{'file_path':r['file_path'],'source_sha256':hashlib.sha256((src/r['file_path']).read_bytes()).hexdigest(),'function_summary':'Fixture numeric processing','summary_model':'test_fixture'} for r in selected]);return 0
            if any(x.endswith('run_task_plans.py') for x in argv):
                self.assertIn('--skip-semantic-review',argv)
                self.assertIn('--generation-only',argv)
                directory=w.root/'planning';directory.mkdir(exist_ok=True)
                candidates=stages.rows(w.artifact('inventory','candidates'))
                routed=[]
                for r in candidates:
                    kind=Path(r['file_path']).stem
                    routed.append({**r,'is_suitable':True,'selected_for_task':kind,'suitable_task_types':[kind],'cluster_id':'F001','cluster_name':'Numeric processing','task_selection_score':95})
                write_rows(directory/'routing.jsonl',routed)
                if '--routing-only' not in argv:
                    plans=copy.deepcopy(self.plans)
                    for plan in plans: plan.pop('semantic_review',None)
                    write_rows(directory/'accepted.jsonl',plans);write_rows(directory/'rejected.jsonl',[])
                atomic_json(directory/'progress.json',{'state':'complete'})
                return 0
            return real_command(w,argv,**kwargs)
        def semantic(w,key,prompt,paths,check):
            d={'file_path':paths[0],'clusters':[{'cluster_name':'Numeric processing','scope':'Numeric processing'}]}
            if key=='taxonomy-merge':d['clusters'][0]['proposal_indices']=[0]
            check(d);return [d]
        def assignment(job, **kwargs):
            return {'response':{'decisions':[{'file_path':p,'cluster_id':'M0000'} for p in job['expected_paths']]}}
        handlers=dict(stages.HANDLERS)
        def preflight_fixture(w):
            path=stages.save(w,'target_counts.json',w.config['targets']);(w.root/'empty_existing').mkdir()
            return {'targets':str(path)},[path]
        handlers['preflight']=preflight_fixture
        with patch.object(Workflow,'command',command),patch.object(stages,'decision_call',semantic), \
                patch('taxonomy_merge.run_codex_job',side_effect=assignment):
            self.assertEqual(Workflow(self.config).run(handlers),0)
        state=json.loads((self.root/'run/workflow_status.json').read_text())
        self.assertEqual(set(state['stages']),set(STAGES))
        self.assertTrue(all(r['status']=='completed' for r in state['stages'].values()))
        report=json.loads((self.root/'run/final_report.json').read_text())
        self.assertEqual(report['counts'],{k:1 for k in KINDS})
        self.assertNotIn('behavioral_validation',report)
        for name in ('audit_report.json','quality_report.json','behavioral_validation.json'):
            self.assertFalse((self.root/'run'/name).exists())
        # No model or worker should run again on a clean resume.
        def forbidden(w):raise AssertionError('Completed stage reran')
        self.assertEqual(Workflow(self.config).run({s:forbidden for s in STAGES}),0)

    def test_export_copies_plans_without_building_tasks(self):
        w=Workflow(self.config);w.root.mkdir()
        directory=w.root/'planning';directory.mkdir()
        plans=copy.deepcopy(self.plans)
        write_rows(directory/'accepted.jsonl',plans)
        w.state={'stages':{'export':{'attempt':1}}}
        result,_=stages.export(w)
        self.assertEqual(stages.rows(result['plans']),plans)
        self.assertEqual({p.name for p in Path(result['dataset']).iterdir()}, {'plans.jsonl','manifest.json'})

    def test_constraints_without_verification(self):
        from validate_batch_plans import validate_plan, focus_declaration
        for plan in copy.deepcopy(self.plans):
            plan.pop('verification',None)
            plan.get('ground_truth',{}).pop('verification_oracle',None)
            plan.get('learning_summary',{}).pop('verification_ideas',None)
            self.assertEqual(validate_plan(plan,self.source,require_verification=False)['validation']['structural_checks'],'passed')
            if plan['task_type']=='code_completion':
                plan['ground_truth']['line_end']=3
                with self.assertRaises(ValueError):validate_plan(plan,self.source,require_verification=False)
        focus_declaration({'name':'MyServer#initialize','declaration_line':1},['def initialize(parent = nil)\n'],'.lym')

    def test_prefilter_deduplicates_before_summary_and_keeps_dependency_paths(self):
        imported=self.root/'prefilter';source=imported/'source';source.mkdir(parents=True)
        inventory=[]
        entries=[('excluded/a.py','excluded','same'),('eligible/b.py','eligible','same'),
                 ('eligible/c.py','eligible','same'),('review/a.py','review','same'),
                 ('review/d.py','review','other'),('review/e.py','review','other')]
        for path,bucket,content in entries:
            file=source/path;file.parent.mkdir(parents=True,exist_ok=True);file.write_text(content)
            inventory.append({'file_path':path,'bucket':bucket,'category':'implementation',
                              'summary_eligible':bucket=='eligible','source_sha256':stages.sha(file),
                              'source_profile':{'significant_lines':10}})
        write_rows(imported/'inventory.jsonl',inventory)
        atomic_json(imported/'report.json',{'source_root':str(self.source),'minimum_significant_lines':1,'total_files':6})
        self.config['software']['prefilter_artifacts']=str(imported)
        w=Workflow(self.config);w.root.mkdir();w.state={'stages':{}}
        original=(imported/'inventory.jsonl').read_bytes()
        result,_=stages.source_filter(w);w.state['stages']['source_filter']={'result':result}
        self.assertEqual(len(stages.rows(result['duplicates'])),1)
        self.assertEqual((imported/'inventory.jsonl').read_bytes(),original)
        def review(w,key,prompt,paths,check):return [{'file_path':paths[0],'eligible':True,'reason':'fixture implementation'}]
        with patch.object(stages,'decision_call',review):result,_=stages.filter_review(w)
        w.state['stages']['filter_review']={'result':result}
        selected=stages.rows(result['eligible']);self.assertEqual(len(selected),2)
        self.assertEqual(len(stages.rows(result['duplicates'])),3)
        self.assertNotIn('excluded/a.py',{r['file_path'] for r in selected})
        self.assertEqual(len(stages.rows(result['inventory'])),6)
        report=json.loads(Path(result['report']).read_text())
        self.assertEqual(report['total'],report['eligible']+report['excluded']+report['duplicates'])
        def summarize(argv,**kwargs):
            requested=stages.rows(Path(argv[argv.index('--input-manifest')+1]))
            self.assertEqual(len(requested),2)
            write_rows(w.root/'summaries.jsonl',[{**row,'function_summary':'fixture'} for row in requested])
        with patch.object(w,'command',summarize):result,_=stages.summaries(w)
        w.state['stages']['summaries']={'result':result}
        duplicate_bytes=(w.root/'duplicate_sources.jsonl').read_bytes()
        result,_=stages.inventory(w)
        self.assertEqual(len(stages.rows(result['inventory'])),6)
        self.assertEqual(len(stages.rows(result['candidates'])),2)
        self.assertEqual((w.root/'duplicate_sources.jsonl').read_bytes(),duplicate_bytes)

    def test_quota_shortfall_not_success(self):
        w=Workflow(self.config);w.root.mkdir()
        ledger=w.root/'plans.jsonl';write_rows(ledger,[])
        report=w.root/'audit.json';atomic_json(report,{'passed':True})
        w.state={'stages':{'export':{'result':{'plans':str(ledger),'dataset':str(w.root/'delivery')}},'audit':{'result':{'report':str(report)}},'behavioral_validation':{'result':{'status':'not_run'}},'summaries':{'result':{'count':0}},'usage_report':{'result':{'report':str(w.root/'usage.json')}}}}
        result,_=stages.finalize(w)
        self.assertEqual(result['status'],'incomplete')

if __name__=='__main__':unittest.main()
