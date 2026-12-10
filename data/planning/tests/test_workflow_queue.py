import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/workflow'))
import run_queue as q

class QueueTests(unittest.TestCase):
    def test_admission_reserves_full_worker_count(self):
        self.assertFalse(q.can_launch(66,16,64))
        self.assertFalse(q.can_launch(49,16,64))
        self.assertTrue(q.can_launch(48,16,64))
        self.assertFalse(q.can_launch(64,16,64))

    def test_model_wrapper_and_binary_count_as_one_job(self):
        config=q.BASE/'configs/software/example.json'
        root=str(q.BASE/'work/example')
        snapshot=[(1,['python',str(q.BASE/'src/workflow/run.py'),'--config',str(config)]),
                  (2,['codex','--output-last-message',root+'/jobs/a.final.txt']),
                  (3,['codex-bin','--output-last-message',root+'/jobs/a.final.txt']),
                  (4,['codex','--output-last-message',str(q.BASE/'work/standalone/a.final.txt')])]
        with patch.object(q,'load_config',return_value={'run_root':root,'workers':{'model':16}}):
            reservations,actual,reserved=q.capacity(snapshot)
        self.assertEqual(actual,2)
        self.assertEqual(reserved,17)

    def test_capacity_counts_runtime_control_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            q.atomic_json(root/'planning/control.json', {'routing_workers':40,'planning_workers':40})
            config=q.BASE/'configs/software/example.json'
            snapshot=[(1,['python',str(q.BASE/'src/workflow/run.py'),'--config',str(config)])]
            with patch.object(q,'load_config',return_value={'run_root':str(root),'workers':{'model':16}}):
                reservations,actual,reserved=q.capacity(snapshot)
            self.assertEqual(actual,0)
            self.assertEqual(reserved,40)
            self.assertEqual(reservations[str(root)]['workers'],40)

    def test_runtime_control_validation_rejects_invalid_reservations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            for control in ({'routing_workers':65},{'planning_workers':True},{'planning_workers':0}):
                q.atomic_json(root/'planning/control.json',control)
                with self.assertRaises(ValueError):
                    q.model_worker_reservation({'run_root':str(root),'workers':{'model':16}})

    def test_fifo_launches_one_and_does_not_retry_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory=Path(tmp)
            configs={str(directory/n):{'run_root':str(directory/(n+'-run')),'workers':{'model':16}} for n in ['a','b']}
            entries=[{'name':n,'config':path,'config_sha256':q.fingerprint(c),
                      'run_root':c['run_root'],'workers':16,'status':'queued'}
                     for n,(path,c) in zip(['a','b'],configs.items())]
            state={'limit':64,'entries':entries}
            with patch.object(q,'processes',return_value=[]),patch.object(q,'capacity',return_value=({},0,48)), \
                 patch.object(q,'load_config',side_effect=lambda p:configs[p]),patch.object(q.subprocess,'Popen') as launch:
                launch.return_value.pid=123
                q.tick(state,directory)
                self.assertEqual(launch.call_count,1)
                self.assertEqual([e['status'] for e in entries],['running','queued'])
                q.tick(state,directory)
                self.assertEqual(entries[0]['status'],'failed')
                self.assertEqual(entries[1]['status'],'running')
                self.assertEqual(launch.call_count,2)
