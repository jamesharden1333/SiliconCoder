"""File and client helpers for the repair experiment."""
import hashlib
import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def now():return datetime.now(timezone.utc).isoformat()


def read(p):return json.loads(Path(p).read_text(encoding='utf-8'))


def sha(p):
    h=hashlib.sha256()
    with Path(p).open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''):h.update(block)
    return h.hexdigest()


def save(p,value):
    p=Path(p);p.parent.mkdir(parents=True,exist_ok=True);tmp=p.with_name('.'+p.name+'.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        json.dump(value,f,ensure_ascii=False,indent=2);f.write('\n');f.flush();os.fsync(f.fileno())
    os.replace(tmp,p)


def jsonl(p,rows):
    p=Path(p);tmp=p.with_name('.'+p.name+'.tmp')
    with tmp.open('w',encoding='utf-8') as f:
        for row in rows:f.write(json.dumps(row,ensure_ascii=False)+'\n')
        f.flush();os.fsync(f.fileno())
    os.replace(tmp,p)


def transport():
    spec=importlib.util.spec_from_file_location('bench_review_transport',ROOT/'runtime/clients.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def load_key(config):
    env=config['provider']['api_key_env'];key=os.environ.get(env)
    if not key:
        path=Path(config['credential_file'])
        if path.stat().st_mode&0o077:raise ValueError('Credential must be private')
        values=[l.split('=',1)[1].strip().strip('\"\'') for l in path.read_text().splitlines()
                if l.startswith(env + '=')]
        if len(values)!=1 or not values[0]:raise ValueError('Missing judge credential')
        key=values[0];os.environ[env]=key
    return key
