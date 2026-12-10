import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/workflow'))
from engine import Workflow

class TimeoutResumeTests(unittest.TestCase):
    def test_only_timeout_increase_preserves_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            config={'run_root':tmp,'model_timeout':1200,'workers':{'model':16},
                    'software':{'presets':('one','two')}}
            calls=[]
            def handler(w):
                calls.append(w.current_stage)
                return {},[]
            Workflow(config).run({'preflight':handler},until='preflight')
            updated={**config,'model_timeout':1800}
            Workflow(updated).run({'preflight':handler},until='preflight')
            self.assertEqual(calls,['preflight'])
            state=json.loads((Path(tmp)/'workflow_status.json').read_text())
            self.assertEqual(state['runtime_config_changes'][0]['old'],1200)
            self.assertEqual(state['runtime_config_changes'][0]['new'],1800)
            for changed in [{**updated,'model_timeout':1200},
                            {**updated,'model_timeout':2400,'workers':{'model':8}}]:
                with self.assertRaisesRegex(ValueError,'Configuration changed'):
                    Workflow(changed).run({'preflight':handler},until='preflight')
            Workflow(updated).run({'preflight':handler},until='preflight')
            self.assertEqual(calls,['preflight'])

    def test_unverified_previous_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            config={'run_root':tmp,'model_timeout':1200}
            Workflow(config).run({'preflight':lambda w:({},[])},until='preflight')
            (Path(tmp)/'resolved_config.json').write_text(json.dumps({**config,'model_timeout':1400}))
            with self.assertRaisesRegex(ValueError,'Configuration changed'):
                Workflow({**config,'model_timeout':1800}).run({},until='preflight')
