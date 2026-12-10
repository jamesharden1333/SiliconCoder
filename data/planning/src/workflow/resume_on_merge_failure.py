#!/usr/bin/env python3
"""One-shot, explicitly armed transition from a live legacy merge to v2."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

from config import BASE, fingerprint, load_config
from engine import STAGES
from run_codex_batch_plans import atomic_json


def stamp():
    return datetime.now(timezone.utc).isoformat()


def process_identity(pid):
    """Start ticks prevent accidentally signalling a reused process ID."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        argv = Path(f'/proc/{pid}/cmdline').read_bytes().decode().split('\0')
        return {'start_ticks': fields[19], 'argv': [a for a in argv if a]}
    except (OSError, UnicodeError, IndexError):
        return None


def merge_statuses(root):
    for path in (root/'semantic/jobs').glob('taxonomy-merge*/*/attempt-*.status.json'):
        try:
            yield path, json.loads(path.read_text())
        except (OSError, ValueError):
            # The workflow writes atomically; tolerate transient filesystem reads.
            continue


def is_generation_failure(status):
    error = str(status.get('error', ''))
    return (status.get('state') == 'failed' and not status.get('interrupted')
            and 'interrupted' not in error.lower()
            and not error.startswith(('Codex exit status -15', 'Codex exit status -2')))


def next_failure(root, state):
    ignored = set(state['baseline_failures'])
    found = [(path, status) for path, status in merge_statuses(root)
             if str(path) not in ignored and is_generation_failure(status)
             and status.get('started_at', 0) >= state['workflow_started_at']]
    return min(found, key=lambda item: item[1].get('started_at', 0)) if found else None


def restart(state, state_path, trigger):
    root = Path(state['run_root'])
    config = load_config(state['config'])
    if str(root) != config['run_root'] or fingerprint(config) != state['config_sha256']:
        raise ValueError('Configuration changed since the conditional restart was armed')
    pid = state['workflow_pid']
    identity = process_identity(pid)
    if identity is not None and identity != state['workflow_identity']:
        raise ValueError('Workflow PID identity changed; refusing to signal it')
    state.update(status='stopping_legacy', trigger=str(trigger[0]),
                 failure=trigger[1], triggered_at=stamp())
    atomic_json(state_path, state)
    if identity is not None:
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic()+60
    while process_identity(pid) == state['workflow_identity']:
        if time.monotonic() >= deadline:
            raise RuntimeError('Legacy process did not stop gracefully; no replacement launched')
        time.sleep(0.5)
    # Hold the same lock as Workflow.run while checking and annotating checkpoints.
    with (root/'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        workflow_path = root/'workflow_status.json'
        workflow = json.loads(workflow_path.read_text())
        if workflow['config_sha256'] != state['config_sha256']:
            raise ValueError('Checkpoint configuration changed')
        if workflow['stages']['taxonomy'].get('status') == 'completed':
            # The legacy task may finish between detection and graceful shutdown.
            # Preserve its fully validated taxonomy and resume downstream stages.
            resume_stage = next((s for s in STAGES if workflow['stages'].get(s, {}).get('status') != 'completed'), None)
        else:
            resume_stage = 'taxonomy'
            if any(s in workflow['stages'] for s in STAGES[STAGES.index('taxonomy')+1:]):
                raise ValueError('Unexpected downstream checkpoint while taxonomy is incomplete')
        backup = root/'restarts'/('conditional-v2-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
        backup.mkdir(parents=True)
        for filename in ('workflow_status.json', 'resolved_config.json', 'taxonomy.discarded.jsonl',
                         'taxonomy_report.json', 'taxonomy.json'):
            source = root/filename
            if source.is_file():
                shutil.copy2(source, backup/filename)
        record = {'resumed_at':stamp(), 'reason':'User requested v2 after the next legacy taxonomy merge failure',
                  'trigger':str(trigger[0]), 'previous_pid':pid,
                  'merge_strategy':'catalog_assignment_v2', 'assignment_batch_size':50,
                  'restart_from':resume_stage, 'checkpoint_backup':str(backup)}
        workflow.setdefault('manual_resumes', []).append(record)
        if resume_stage:
            workflow.update(status='restart_pending', current_stage=resume_stage, updated_at=stamp())
            workflow.pop('error', None)
        atomic_json(workflow_path, workflow)
    if resume_stage is None:
        state.update(status='completed_without_restart', checkpoint_backup=str(backup))
        atomic_json(state_path, state)
        return
    log_path = root/('resume-conditional-v2-'+backup.name.removeprefix('conditional-v2-')+'.log')
    command = [sys.executable, '-u', str(BASE/'src/workflow/run.py'), '--config', state['config']]
    state.update(status='launching_v2', checkpoint_backup=str(backup), log=str(log_path), command=command)
    atomic_json(state_path, state)
    with log_path.open('a') as log:
        child = subprocess.Popen(command, cwd=BASE, stdout=log, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    state.update(status='restarted', new_pid=child.pid, restarted_at=stamp(), restart_from=resume_stage)
    atomic_json(backup/'launch.json', state)
    atomic_json(state_path, state)
    # Catch immediate startup/lock failures without waiting for the whole workflow.
    time.sleep(3)
    if child.poll() is not None:
        state.update(status='replacement_exited', exit_code=child.returncode)
        atomic_json(state_path, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    with args.state.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(args.state.read_text())
        if state['status'] != 'watching':
            return
        state.update(monitor_pid=os.getpid(), monitor_started_at=stamp())
        atomic_json(args.state, state)
        root = Path(state['run_root'])
        try:
            while True:
                failure = next_failure(root, state)
                if failure:
                    restart(state, args.state, failure)
                    break
                workflow = json.loads((root/'workflow_status.json').read_text())
                if workflow['stages'].get('taxonomy', {}).get('status') == 'completed':
                    state.update(status='taxonomy_completed_no_switch', finished_at=stamp())
                    atomic_json(args.state, state)
                    break
                if process_identity(state['workflow_pid']) != state['workflow_identity']:
                    state.update(status='workflow_exited_no_merge_failure', finished_at=stamp())
                    atomic_json(args.state, state)
                    break
                state['last_checked_at'] = stamp()
                atomic_json(args.state, state)
                time.sleep(2)
        except Exception as exc:
            state.update(status='monitor_failed', error=f'{type(exc).__name__}: {exc}', failed_at=stamp())
            atomic_json(args.state, state)
            raise


if __name__ == '__main__':
    main()
