#!/usr/bin/env python3
"""Pause selected live workflows when a merge reaches its configured deadline."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import signal
import time

from run_queue import processes
from run_codex_batch_plans import atomic_json


def timed_out(status, seconds, now):
    if status.get('state')=='failed':
        return status.get('elapsed_seconds',0)>=seconds and 'timed out' in status.get('error','')
    return status.get('state')=='running' and now-status.get('started_at',now)>=seconds


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state',type=Path,required=True)
    args=parser.parse_args()
    with args.state.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state=json.loads(args.state.read_text());state['monitor_pid']=os.getpid()
        while True:
            snapshot=processes()
            for target in state['targets']:
                if target['status']!='watching':continue
                root=Path(target['run_root']);workflow=json.loads((root/'workflow_status.json').read_text())
                matching=[pid for pid,argv in snapshot if target['config'] in argv and any(a.endswith('/workflow/run.py') for a in argv)]
                expired=None
                for path in (root/'semantic/jobs').glob('taxonomy-merge*/*/attempt-*.status.json'):
                    try:s=json.loads(path.read_text())
                    except (OSError,ValueError):continue
                    if s.get('started_at',0)>=target['since'] and timed_out(s,target['timeout'],time.time()):
                        expired=path;break
                if expired:
                    for pid in matching:
                        try:os.kill(pid,signal.SIGTERM)
                        except ProcessLookupError:pass
                    target.update(status='pause_requested',reason='Classification merge reached 1800 seconds; user requested pause without automatic retry',
                                  trigger=str(expired),stopped_pids=matching,requested_at=datetime.now(timezone.utc).isoformat())
                    atomic_json(root/'paused_on_merge_timeout.json',target)
                    print(json.dumps(target),flush=True)
                elif not matching:
                    target.update(status='process_exited',workflow_status=workflow.get('status'))
                elif workflow.get('current_stage') not in ('taxonomy','preflight','source_filter','filter_review','summaries'):
                    target.update(status='merge_completed',current_stage=workflow.get('current_stage'))
            # Verify graceful stop; the workflow signal handler stops model children.
            live={pid for pid,argv in processes()}
            for target in state['targets']:
                if target['status']=='pause_requested' and not any(pid in live for pid in target['stopped_pids']):
                    target['status']='paused'
                    atomic_json(Path(target['run_root'])/'paused_on_merge_timeout.json',target)
            state['updated_at']=datetime.now(timezone.utc).isoformat()
            state['status']='complete' if all(t['status'] not in ('watching','pause_requested') for t in state['targets']) else 'watching'
            atomic_json(args.state,state)
            if state['status']=='complete':return
            time.sleep(10)


if __name__=='__main__':main()
