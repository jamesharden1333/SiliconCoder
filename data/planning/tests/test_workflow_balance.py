"""Workflow balancing preserves model decisions and checkpoint evidence."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))
sys.path.insert(0, str(BASE / 'src/workflow'))
import config
import stages
from engine import Workflow, sha, verify_checkpoint
from run_codex_batch_plans import write_rows


class WorkflowBalanceTests(unittest.TestCase):
    def test_available_balances_and_preserves_initial_checkpoint(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                (root/'planning').mkdir()
                records=[{'file_path':str(i), 'source_sha256':str(i), 'is_suitable':True,
                          'selected_for_task':'code_completion',
                          'suitable_task_types':(['code_completion'] if i==0 else ['debug','code_completion'])}
                         for i in range(4)]
                records.append({'file_path':'excluded','is_suitable':False,'selected_for_task':None})
                write_rows(root/'planning/routing.jsonl',records)
                write_rows(root/'candidates.jsonl',records)
                w=Workflow({'run_root':tmp,'selection_mode':'available','balance_routing':enabled})
                w.state={'stages':{'inventory':{'result':{'candidates':str(root/'candidates.jsonl')}}}}
                with patch.object(w,'command'), patch.object(stages,'planner_command',return_value=['fixture']):
                    result,artifacts=stages.routing(w)
                initial=stages.rows(root/'routing.initial.jsonl')
                self.assertEqual(initial,records)
                routed=stages.rows(root/'planning/routing.jsonl')
                self.assertEqual(routed[-1],records[-1])
                self.assertEqual(routed[0]['selected_for_task'],'code_completion')
                if enabled:
                    report=json.loads(Path(result['balance_report']).read_text())
                    self.assertEqual(report['assigned_counts'],{'code_completion':2,'debug':2})
                    self.assertEqual(report['changed_assignments'],2)
                    self.assertIsNone(report['targets'])
                    self.assertEqual(routed,stages.rows(Path(result['routing'])))
                    for row in routed[:-1]:
                        self.assertIn(row['selected_for_task'],row['suitable_task_types'])
                else:
                    self.assertEqual(routed,records)
                    self.assertNotIn('balance_report',result)
                checkpoint={'result':result,'artifacts':{str(p):sha(p) for p in artifacts}}
                verify_checkpoint('routing',checkpoint)
                Path(result['routing']).write_text('tampered')
                with self.assertRaises(ValueError):verify_checkpoint('routing',checkpoint)

    def test_config_opt_in_and_invalid_value(self):
        profile=config.load_config(BASE/'configs/software/ibex.balanced.json')
        self.assertTrue(profile['balance_routing'])
        self.assertIsNone(profile['targets'])
        legacy=config.load_config(BASE/'configs/software/ibex.json')
        self.assertNotIn('balance_routing',legacy)
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'bad.json'
            profile['balance_routing']='true'
            path.write_text(json.dumps(profile))
            with self.assertRaisesRegex(ValueError,'balance_routing must be a boolean'):
                config.load_config(path)
