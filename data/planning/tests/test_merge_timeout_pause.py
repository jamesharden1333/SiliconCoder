from pathlib import Path
import sys
import unittest
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src/workflow'))
from pause_on_merge_timeout import timed_out

class MergeTimeoutPauseTests(unittest.TestCase):
    def test_deadline_and_error_types(self):
        self.assertFalse(timed_out({'state':'running','started_at':100},1800,1899))
        self.assertTrue(timed_out({'state':'running','started_at':100},1800,1900))
        self.assertFalse(timed_out({'state':'complete','started_at':100},1800,2500))
        self.assertTrue(timed_out({'state':'failed','elapsed_seconds':1800.5,'error':'timed out after 1800 seconds'},1800,2500))
        self.assertFalse(timed_out({'state':'failed','elapsed_seconds':1800.5,'error':'invalid JSON'},1800,2500))
        self.assertFalse(timed_out({'state':'failed','elapsed_seconds':1200.5,'error':'timed out'},1800,2500))
