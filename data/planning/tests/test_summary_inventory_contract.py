import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE/'src'))
sys.path.insert(0,str(BASE/'src/workflow'))
import stages
from engine import Workflow, verify_checkpoint
from run_codex_batch_plans import write_rows, atomic_json


class SummaryInventoryContractTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.w=Workflow({'run_root':str(self.root),'software':{'name':'cocotb'},
                         'summary_config':'unused','workers':{'summary':1},'targets':None})
        self.inputs=[{'file_path':'a.py','source_sha256':'a'},
                     {'file_path':'b.py','source_sha256':'b'}]
        write_rows(self.root/'eligible.jsonl',self.inputs)
        self.w.state={'stages':{
            'filter_review':{'result':{'eligible':str(self.root/'eligible.jsonl'),'duplicates':'unused'}},
            'source_filter':{'result':{'source_root':str(self.root)}}}}

    def test_summary_output_guards(self):
        valid=[{**r,'function_summary':'Behavior'} for r in self.inputs]
        cases=[('missing',valid[:1],'Summary coverage mismatch'),
               ('duplicate_path',[valid[0],valid[0]],'Summary coverage mismatch'),
               ('extra_path',valid+[dict(valid[0],file_path='extra.py')],'Summary coverage mismatch'),
               ('changed_hash',[dict(valid[0],source_sha256='changed'),valid[1]],'Invalid summary'),
               ('empty_summary',[dict(valid[0],function_summary='  '),valid[1]],'Invalid summary')]
        for name,output,error in cases:
            with self.subTest(name=name):
                with patch.object(self.w,'command',side_effect=lambda *a,**kw:write_rows(self.root/'summaries.jsonl',output)):
                    with self.assertRaisesRegex(ValueError,error):stages.summaries(self.w)

    def test_terminal_summary_discard_counts_as_resolved_coverage(self):
        def generated(*args, **kwargs):
            write_rows(self.root/'summaries.jsonl', [{**self.inputs[0], 'function_summary':'Behavior'}])
            write_rows(self.root/'summaries.discarded.jsonl', [{**self.inputs[1],
                'state':'invalid_generation_discarded', 'failure_count':3,
                'reason':'three request timeouts', 'policy_log':'fixture-policy.json'}])
        with patch.object(self.w, 'command', side_effect=generated):
            result, artifacts = stages.summaries(self.w)
        self.assertEqual(result['count'], 1)
        self.assertEqual(result['discarded_count'], 1)
        self.assertIn(self.root/'summaries.discarded.jsonl', artifacts)

    def test_duplicate_input_stops_before_model(self):
        write_rows(self.root/'eligible.jsonl',[self.inputs[0],dict(self.inputs[1],source_sha256='a')])
        with patch.object(self.w,'command') as command:
            with self.assertRaisesRegex(ValueError,'Duplicate summary inputs'):stages.summaries(self.w)
            command.assert_not_called()

    def test_legacy_inventory_dedup_keeps_dependency_paths(self):
        records=[{'file_path':'a.py','source_sha256':'same'},
                 {'file_path':'b.py','source_sha256':'same'},
                 {'file_path':'dependency.h','source_sha256':'dependency'}]
        write_rows(self.root/'input.jsonl',records)
        write_rows(self.root/'summaries.jsonl',[{**r,'function_summary':'Behavior'} for r in records[:2]])
        self.w.state={'stages':{
            'filter_review':{'result':{'inventory':str(self.root/'input.jsonl')}},
            'summaries':{'result':{'summaries':str(self.root/'summaries.jsonl')}}}}
        result,_=stages.inventory(self.w)
        self.assertEqual(len(stages.rows(result['inventory'])),3)
        self.assertEqual([r['file_path'] for r in stages.rows(result['candidates'])],['a.py'])
        self.assertEqual(stages.rows(self.root/'duplicate_sources.jsonl'),
                         [{'file_path':'b.py','duplicate_of':'a.py'}])
        self.assertEqual(json.loads(Path(result['report']).read_text())['deduplication_stage'],
                         'legacy_after_summaries')


class SummaryMismatchDiscardTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.prefilter=self.root/'prefilter'
        self.source=self.prefilter/'source';self.source.mkdir(parents=True)
        records=[]
        for path,bucket in [('a_stale.py','review'),('b_valid.py','eligible')]:
            # Identical source content must not let a stale summary suppress the valid seed.
            (self.source/path).write_text('def calculate(value):\n    return value + 1\n')
            records.append({'file_path':path,'bucket':bucket,'category':'implementation',
                            'summary_eligible':bucket=='eligible',
                            'source_sha256':stages.sha(self.source/path)})
        self.records=records
        write_rows(self.prefilter/'inventory.jsonl',records)
        atomic_json(self.prefilter/'report.json',{'source_root':str(self.source),
                    'minimum_significant_lines':1,'total_files':len(records)})
        self.cache=self.root/'cached.jsonl'
        self.cached=[{**r,'source_sha256':'stale' if i==0 else r['source_sha256'],
                      'summary_model':'fixture','function_summary':'Increment input'}
                     for i,r in enumerate(records)]
        write_rows(self.cache,self.cached)
        provider=self.root/'provider.json';atomic_json(provider,{'provider':{'model':'fixture'}})
        self.config={'run_root':str(self.root/'run'),'existing_summaries_only':True,
                     'software':{'name':'cocotb','source_root':str(self.source),
                                 'prefilter_artifacts':str(self.prefilter),'summary_cache':str(self.cache)},
                     'summary_config':str(provider),'minimum_code_lines':1,'workers':{'model':1},
                     'targets':None}
        self.w=Workflow(self.config);self.w.root.mkdir();self.w.state={'stages':{}}

    def test_mismatch_is_discarded_before_review_summaries_and_candidates(self):
        original=self.cache.read_bytes()
        original_inventory=(self.prefilter/'inventory.jsonl').read_bytes()
        result,artifacts=stages.source_filter(self.w)
        self.w.state['stages']['source_filter']={'result':result}
        self.assertEqual(result['discarded_summary_count'],1)
        ledger=Path(result['discarded_summaries'])
        self.assertIn(ledger,artifacts)
        self.assertEqual(stages.rows(ledger),[{
            'file_path':'a_stale.py','reason':'summary_source_hash_mismatch',
            'summary_sha256':'stale','snapshot_sha256':self.records[0]['source_sha256'],
            'summary_cache':str(self.cache)}])
        report=json.loads(Path(result['report']).read_text())
        self.assertEqual(report['discarded_summary_count'],1)
        self.assertEqual(report['unique_eligible'],1)
        excluded=stages.rows(result['inventory'])[0]
        self.assertEqual(excluded['bucket'],'excluded')
        self.assertEqual(excluded['category'],'summary_source_hash_mismatch')
        self.assertFalse(excluded['summary_eligible'])
        with patch.object(stages,'decision_call',side_effect=AssertionError('Discarded case reached model')), \
             patch.object(self.w,'command',side_effect=AssertionError('Unexpected model command')):
            result,_=stages.filter_review(self.w)
            self.w.state['stages']['filter_review']={'result':result}
            self.assertEqual([r['file_path'] for r in stages.rows(result['eligible'])],['b_valid.py'])
            result,_=stages.summaries(self.w)
            self.w.state['stages']['summaries']={'result':result}
            self.assertEqual([r['file_path'] for r in stages.rows(result['summaries'])],['b_valid.py'])
            result,_=stages.inventory(self.w)
        self.assertEqual([r['file_path'] for r in stages.rows(result['candidates'])],['b_valid.py'])
        self.assertEqual(len(stages.rows(result['inventory'])),2)
        self.assertEqual(self.cache.read_bytes(),original)
        self.assertEqual((self.prefilter/'inventory.jsonl').read_bytes(),original_inventory)

    def test_no_mismatch_writes_empty_ledger(self):
        for row,source in zip(self.cached,self.records):row['source_sha256']=source['source_sha256']
        write_rows(self.cache,self.cached)
        result,artifacts=stages.source_filter(self.w)
        self.assertEqual(result['discarded_summary_count'],0)
        self.assertEqual(Path(result['discarded_summaries']).read_text(),'')
        self.assertIn(Path(result['discarded_summaries']),artifacts)

    def test_all_mismatched_are_recorded_then_no_eligible_input_is_reported(self):
        for row in self.cached:row['source_sha256']='stale'
        write_rows(self.cache,self.cached)
        result,_=stages.source_filter(self.w)
        self.assertEqual(result['discarded_summary_count'],2)
        self.w.state['stages']['source_filter']={'result':result}
        with patch.object(stages,'decision_call',side_effect=AssertionError('No candidate should reach model')):
            with self.assertRaisesRegex(ValueError,'No eligible sources'):stages.filter_review(self.w)

    def test_snapshot_corruption_still_fails(self):
        (self.source/'a_stale.py').write_text('tampered')
        with self.assertRaisesRegex(ValueError,'Snapshot mismatch'):stages.source_filter(self.w)

    def test_missing_summary_path_still_fails(self):
        write_rows(self.cache,self.cached+[dict(self.cached[0],file_path='missing.py')])
        with self.assertRaisesRegex(ValueError,'Summary source paths missing'):stages.source_filter(self.w)

    def test_conflicting_summary_records_still_fail(self):
        write_rows(self.cache,self.cached+[dict(self.cached[0],source_sha256='conflict')])
        with self.assertRaisesRegex(ValueError,'Conflicting summary records'):stages.source_filter(self.w)

    def test_resume_reuses_exclusion_and_verifies_ledger_integrity(self):
        handlers={'preflight':lambda w:({},[]),'source_filter':stages.source_filter}
        self.assertEqual(Workflow(self.config).run(handlers,until='source_filter'),0)
        state=json.loads((self.w.root/'workflow_status.json').read_text())
        record=state['stages']['source_filter']
        self.assertEqual(record['result']['discarded_summary_count'],1)
        with patch.object(stages,'source_filter',side_effect=AssertionError('Completed stage reran')):
            handlers['source_filter']=stages.source_filter
            self.assertEqual(Workflow(self.config).run(handlers,until='source_filter'),0)
        verify_checkpoint('source_filter',record)
        Path(record['result']['discarded_summaries']).write_text('')
        with self.assertRaisesRegex(ValueError,'artifact changed'):
            Workflow(self.config).run(handlers,until='source_filter')
