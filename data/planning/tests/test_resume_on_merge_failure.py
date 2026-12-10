import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'src/workflow'))
import resume_on_merge_failure as monitor


class ConditionalMergeRestartTests(unittest.TestCase):
    def test_only_new_real_failures_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            a=root/'semantic/jobs/taxonomy-merge-schema0/hash/attempt-001.status.json'
            a.parent.mkdir(parents=True)
            status={'state':'running','started_at':20}
            monitor.atomic_json(a,status)
            state={'baseline_failures':[], 'workflow_started_at':10}
            self.assertIsNone(monitor.next_failure(root,state))
            monitor.atomic_json(a,{**status,'state':'complete'})
            self.assertIsNone(monitor.next_failure(root,state))
            monitor.atomic_json(a,{**status,'state':'failed','error':'coverage error'})
            self.assertEqual(monitor.next_failure(root,state)[0],a)
            state['baseline_failures']=[str(a)]
            self.assertIsNone(monitor.next_failure(root,state))
            state['baseline_failures']=[]
            monitor.atomic_json(a,{'state':'failed','started_at':1,'error':'old timeout'})
            self.assertIsNone(monitor.next_failure(root,state))

    def test_interruptions_are_not_failures(self):
        for status in [{'state':'failed','interrupted':True},
                       {'state':'failed','error':'interrupted_before_start'},
                       {'state':'failed','error':'Codex exit status -15'},
                       {'state':'running','elapsed_seconds':1900}]:
            self.assertFalse(monitor.is_generation_failure(status))
        for error in ['timeout','invalid JSON','missing index']:
            self.assertTrue(monitor.is_generation_failure({'state':'failed','error':error}))

    def test_reused_pid_is_never_signalled(self):
        config={'run_root':'/test','x':1}
        state={'config':'fixture','run_root':'/test','config_sha256':monitor.fingerprint(config),
               'workflow_pid':123,'workflow_identity':{'start_ticks':'1','argv':['original']}}
        with patch.object(monitor,'load_config',return_value=config), \
                patch.object(monitor,'process_identity',return_value={'start_ticks':'2','argv':['different']}), \
                patch.object(monitor.os,'kill') as kill:
            with self.assertRaisesRegex(ValueError,'identity changed'):
                monitor.restart(state,Path('/not-used'),(Path('/trigger'),{}))
            kill.assert_not_called()

    def test_restart_preserves_checkpoint_and_uses_same_root_and_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            config={'run_root':str(root)}
            state={'status':'watching','config':'fixture','run_root':str(root),
                   'config_sha256':monitor.fingerprint(config),'workflow_pid':123,
                   'workflow_identity':{'start_ticks':'1','argv':['original']}}
            workflow={'config_sha256':state['config_sha256'],'status':'failed','current_stage':'taxonomy',
                      'stages':{'summaries':{'status':'completed','result':{'count':42}},
                                'taxonomy':{'status':'failed','attempt':3}}}
            monitor.atomic_json(root/'workflow_status.json',workflow)
            monitor.atomic_json(root/'planning/control.json',{'routing_workers':40,'planning_workers':40})
            with patch.object(monitor,'load_config',return_value=config), \
                    patch.object(monitor,'process_identity',return_value=None), \
                    patch.object(monitor.subprocess,'Popen') as launch, \
                    patch.object(monitor.time,'sleep'):
                launch.return_value.pid=456
                launch.return_value.poll.return_value=None
                monitor.restart(state,root/'watch.json',(root/'failed.status.json',{'state':'failed'}))
            self.assertEqual(state['status'],'restarted')
            self.assertEqual(state['new_pid'],456)
            saved=json.loads((root/'workflow_status.json').read_text())
            self.assertEqual(saved['stages'],workflow['stages'])
            self.assertEqual(saved['current_stage'],'taxonomy')
            self.assertTrue((Path(state['checkpoint_backup'])/'workflow_status.json').exists())
            self.assertEqual(launch.call_args.args[0][-2:],['--config','fixture'])
            self.assertEqual(json.loads((root/'planning/control.json').read_text())['planning_workers'],40)


if __name__=='__main__':
    unittest.main()
