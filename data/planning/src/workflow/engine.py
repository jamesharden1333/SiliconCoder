"""Locked, checkpointed stage orchestration with artifact integrity checks."""
from __future__ import annotations
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

from config import BASE, fingerprint
sys.path.insert(0, str(BASE / 'src'))
from run_codex_batch_plans import atomic_json

STAGES = (
    'preflight', 'source_filter', 'filter_review', 'summaries', 'taxonomy', 'inventory',
    'routing', 'planning', 'export',
    'usage_report', 'finalize',
)


def workflow_stages(config):
    return STAGES


def stamp(): return datetime.now(timezone.utc).isoformat()
def sha(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def verify_checkpoint(name, record):
    for path, expected in record.get('artifacts', {}).items():
        if not Path(path).is_file() or sha(path) != expected:
            raise ValueError(f'Completed {name} artifact changed: {path}; use a new run_root')
    result = record.get('result', {})
    if name == 'source_filter' and {'source_root', 'inventory'} <= result.keys():
        root = Path(result['source_root']).resolve()
        for line in Path(result['inventory']).read_text().splitlines():
            row = json.loads(line)
            path = (root / row['file_path']).resolve()
            if not path.is_relative_to(root) or not path.is_file() or sha(path) != row['source_sha256']:
                raise ValueError('Source snapshot changed: '+row['file_path'])
    if name == 'export' and {'dataset', 'manifest'} <= result.keys():
        root = Path(result['dataset'])
        expected = json.loads(Path(result['manifest']).read_text())['files']
        actual = {p.relative_to(root).as_posix(): sha(p) for p in root.rglob('*') if p.is_file() and p != Path(result['manifest'])}
        if actual != expected: raise ValueError('Exported dataset changed since checkpoint')


class Workflow:
    def __init__(self, config):
        self.config = config
        self.root = Path(config['run_root'])
        self.state = None
        self.current_stage = None

    def artifact(self, stage, key):
        return Path(self.state['stages'][stage]['result'][key])

    def command(self, argv, *, allowed=(0,), log_name=None):
        path = self.root / 'logs' / (log_name or self.current_stage + '.log')
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as log:
            log.write(f'\n{stamp()} argv={json.dumps([str(a) for a in argv])}\n'); log.flush()
            env = dict(os.environ)
            if self.config.get('invalid_generation_limit'):
                env['WORKFLOW_INVALID_GENERATION_LIMIT'] = str(self.config['invalid_generation_limit'])
            if self.config.get('planning_prompt_version') == 'v4':
                env['WORKFLOW_SOURCE_FIRST_V4'] = '1'
                env.pop('WORKFLOW_BENCH_V3_ROOT', None)
            if self.config.get('planning_prompt_version') == 'v3':
                env['WORKFLOW_BENCH_V3_ROOT'] = str(BASE/'bench_specific_plan_v3_20261008')
            profile = self.root / 'software_profile.json'
            if profile.exists(): env['WORKFLOW_SOFTWARE_PROFILE_PATH'] = str(profile)
            process = subprocess.Popen([str(a) for a in argv], cwd=BASE, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                rc = process.wait()
            except BaseException:
                try: os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError: pass
                try: process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise
        if rc not in allowed: raise RuntimeError(f'Command exit {rc}; see {path}')
        return rc

    def run(self, handlers, until=None):
        active_stages = workflow_stages(self.config)
        if until is not None and until not in active_stages:
            raise ValueError(f'Stage {until} is not part of this workflow')
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / '.lock').open('w') as lock:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError: raise RuntimeError('This workflow is already running') from None
            state_path = self.root / 'workflow_status.json'
            digest = fingerprint(self.config)
            self.state = json.loads(state_path.read_text()) if state_path.exists() else {'config_sha256': digest, 'stages': {}, 'created_at': stamp()}
            if self.state['config_sha256'] != digest:
                prior_path = self.root / 'resolved_config.json'
                previous = json.loads(prior_path.read_text()) if prior_path.exists() else {}
                old_timeout = previous.get('model_timeout')
                new_timeout = self.config.get('model_timeout')
                timeout_only = (
                    fingerprint(previous) == self.state['config_sha256']
                    and type(old_timeout) is int and type(new_timeout) is int
                    and new_timeout > old_timeout
                    and fingerprint({k:v for k,v in previous.items() if k != 'model_timeout'})
                        == fingerprint({k:v for k,v in self.config.items() if k != 'model_timeout'})
                )
                if not timeout_only:
                    raise ValueError('Configuration changed: choose a new run_root instead of mixing artifacts')
                self.state.setdefault('runtime_config_changes', []).append({
                    'changed_at': stamp(), 'field': 'model_timeout',
                    'old': old_timeout, 'new': new_timeout,
                    'previous_config_sha256': self.state['config_sha256'],
                    'config_sha256': digest,
                })
                # Commit the new snapshot first; a crash cannot silently accept unrelated changes.
                atomic_json(prior_path, self.config)
                self.state['config_sha256'] = digest
                atomic_json(state_path, self.state)
            atomic_json(self.root / 'resolved_config.json', self.config)
            for name in active_stages:
                self.current_stage = name
                prior = self.state['stages'].get(name, {})
                if prior.get('status') == 'completed':
                    try:
                        verify_checkpoint(name, prior)
                        if name == 'preflight' and prior.get('result', {}).get('report'):
                            report = json.loads(Path(prior['result']['report']).read_text())
                            expected = report.get('summary_config_sha256')
                            if expected and sha(self.config['summary_config']) != expected:
                                raise ValueError('Summary provider configuration changed; use a new run_root')
                    except Exception as exc:
                        self.state.update(status='failed_integrity_check', current_stage=name, error=str(exc), updated_at=stamp())
                        atomic_json(state_path, self.state)
                        raise
                else:
                    record = {'status': 'running', 'attempt': prior.get('attempt', 0)+1, 'started_at': stamp()}
                    self.state['stages'][name] = record
                    self.state.update(status='running', current_stage=name, updated_at=stamp())
                    atomic_json(state_path, self.state)
                    print(json.dumps({'stage': name, 'status': 'running'}, ensure_ascii=False), flush=True)
                    try:
                        result, artifacts = handlers[name](self)
                        record.update(status='completed', result=result, artifacts={str(Path(p).resolve()): sha(p) for p in artifacts}, finished_at=stamp())
                    except BaseException as exc:
                        record.update(status='failed', error=f'{type(exc).__name__}: {exc}', finished_at=stamp())
                        self.state.update(status='failed', updated_at=stamp())
                        atomic_json(state_path, self.state)
                        raise
                    self.state['updated_at'] = stamp(); atomic_json(state_path, self.state)
                if until == name and name != active_stages[-1]:
                    self.state.update(status='stopped_at_requested_stage', current_stage=name, updated_at=stamp())
                    atomic_json(state_path, self.state)
                    return 0
            outcome = self.state['stages']['finalize']['result']
            self.state.update(status=outcome['status'], updated_at=stamp())
            atomic_json(state_path, self.state)
            return 0 if outcome['status'] == 'completed' else 3
