#!/usr/bin/env python3
"""Persistent FIFO admission queue for workflows sharing a model concurrency budget."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time

from config import BASE, load_config, fingerprint
from run_codex_batch_plans import atomic_json


def stamp():
    return datetime.now(timezone.utc).isoformat()


def processes():
    result=[]
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        try:
            args=[x for x in (path/'cmdline').read_bytes().decode().split('\0') if x]
            if args:
                result.append((int(path.name),args))
        except (OSError,UnicodeError):
            continue
    return result


def model_worker_reservation(config):
    """Reserve the largest configured phase limit, including live planner controls."""
    workers = config['workers']['model']
    path = Path(config['run_root'])/'planning/control.json'
    control = json.loads(path.read_text()) if path.exists() else {}
    for key, maximum in (('routing_workers', 64), ('planning_workers', 128)):
        if key not in control:
            continue
        value = control[key]
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(key + ' must be an integer in 1..' + str(maximum))
        workers = max(workers, value)
    return workers


def capacity(snapshot):
    reservations={}
    jobs=set()
    for pid,args in snapshot:
        if '--config' in args and any(a.endswith('/workflow/run.py') for a in args):
            path=Path(args[args.index('--config')+1])
            if not path.is_absolute():
                path=Path('/proc')/str(pid)/'cwd'/path
            if not path.resolve().is_relative_to(BASE):
                continue
            config=load_config(path)
            reservations[config['run_root']]={'pid':pid,'workers':model_worker_reservation(config)}
        if '--output-last-message' in args:
            target=args[args.index('--output-last-message')+1]
            if target.startswith(str(BASE)+'/'):
                jobs.add(target)
    # Reserve full capacity through single-request stages and between requests.
    # Count unmatched model calls too, e.g. a standalone runner.
    unmatched=sum(not any(p.startswith(root+'/') for root in reservations) for p in jobs)
    reserved=sum(v['workers'] for v in reservations.values())+unmatched
    return reservations,len(jobs),max(reserved,len(jobs))


def can_launch(reserved, workers, limit):
    return reserved+workers<=limit


def tick(state, directory):
    snapshot=processes()
    reservations,actual,reserved=capacity(snapshot)
    state.update(updated_at=stamp(),active_model_jobs=actual,reserved_model_slots=reserved,
                 active_workflows=reservations)
    active_pids={pid for pid,args in snapshot}
    for entry in state['entries']:
        config=load_config(entry['config'])
        if fingerprint(config)!=entry['config_sha256']:
            raise ValueError('Queued configuration changed: '+entry['config'])
        root=Path(config['run_root'])
        current=reservations.get(str(root))
        if current:
            entry.update(status='running',pid=current['pid'])
            continue
        status_path=root/'workflow_status.json'
        saved=json.loads(status_path.read_text()) if status_path.exists() else {}
        if saved.get('status')=='completed':
            entry.update(status='completed',finished_at=saved.get('updated_at'))
        elif entry['status'] in ('running','launching'):
            if entry.get('pid') in active_pids:
                continue
            entry.update(status='failed',finished_at=stamp(),
                         error=saved.get('error') or saved.get('stages',{}).get(saved.get('current_stage'),{}).get('error') or 'Process exited; inspect launch log')
        elif entry['status']=='queued' and saved.get('status')=='failed':
            entry.update(status='failed',error='Existing failed run requires explicit resume')
    atomic_json(directory/'queue.json',state)
    waiting=next((e for e in state['entries'] if e['status']=='queued'),None)
    if waiting:
        waiting['workers'] = model_worker_reservation(load_config(waiting['config']))
    if waiting and can_launch(reserved,waiting['workers'],state['limit']):
        root=Path(waiting['run_root']);root.mkdir(parents=True,exist_ok=True)
        log=root/'queue-launch.log'
        command=[sys.executable,'-u',str(BASE/'src/workflow/run.py'),'--config',waiting['config']]
        waiting.update(status='launching',started_at=stamp(),log=str(log),command=command)
        atomic_json(directory/'queue.json',state)
        with log.open('a') as out:
            proc=subprocess.Popen(command,cwd=BASE,stdin=subprocess.DEVNULL,
                                  stdout=out,stderr=subprocess.STDOUT,start_new_session=True)
        waiting.update(status='running',pid=proc.pid)
        state['reserved_model_slots']+=waiting['workers']
        atomic_json(directory/'queue.json',state)
        print(json.dumps({'event':'launched','name':waiting['name'],'pid':proc.pid,'at':stamp()}),flush=True)
    if all(e['status'] in ('completed','failed') for e in state['entries']):
        state.update(status='finished',finished_at=stamp())
    else:
        state['status']='running'
    atomic_json(directory/'queue.json',state)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue',type=Path,required=True)
    args=parser.parse_args();directory=args.queue.resolve()
    with (directory/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        state=json.loads((directory/'queue.json').read_text())
        state['scheduler_pid']=__import__('os').getpid()
        while True:
            try:
                tick(state,directory)
                state.pop('scheduler_error',None)
            except Exception as exc:
                # Fail closed: never launch work when capacity/configuration is unknown.
                state.update(status='waiting_error',scheduler_error=str(exc),updated_at=stamp())
                atomic_json(directory/'queue.json',state)
                print(json.dumps({'event':'queue_error','error':str(exc),'at':stamp()}),flush=True)
            if state['status']=='finished':
                return
            time.sleep(30)


if __name__=='__main__':
    main()
