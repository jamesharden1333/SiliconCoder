#!/usr/bin/env python3
"""Report persisted plan counts, keeping routing and unaccepted outputs separate."""
# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from collections import Counter
from datetime import datetime,timezone
import json
from pathlib import Path
BASE=Path(__file__).resolve().parents[1]
KINDS=('debug','code_completion','module_implementation','feature_implementation')

def read(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []

def report(root):
    legacy=[json.loads(p.read_text()) for p in (BASE/'plans/slang/sample10/private').glob('*.json')]
    accepted=read(root/'accepted.jsonl')
    all_rows=legacy+accepted
    if len({r['seed_file'] for r in all_rows})!=len(all_rows):raise ValueError('duplicate accepted seed')
    if len({r['task_id'] for r in all_rows})!=len(all_rows):raise ValueError('duplicate task id')
    if any(r.get('semantic_review',{}).get('approved') is not True for r in accepted):raise ValueError('accepted plan missing independent approval')
    counts=Counter(r['task_type'] for r in all_rows)
    routing=read(root/'routing.jsonl')
    rejected=read(root/'rejected.jsonl')
    progress=json.loads((root/'progress.json').read_text()) if (root/'progress.json').exists() else {}
    return {'observed_at':datetime.now(timezone.utc).isoformat(),'target_total':5000,'target_per_kind':1250,
            'accepted_total':len(all_rows),'legacy_count':len(legacy),'new_accepted':len(accepted),
            'counts':{k:counts[k] for k in KINDS},'remaining':{k:max(1250-counts[k],0) for k in KINDS},
            'routed':len(routing),'routing_distribution':dict(Counter(r.get('selected_for_task') or 'unsuitable' for r in routing)),
            'rejected_plans_or_unavailable_sources':len(rejected),'reported_pipeline_state':progress.get('state','preparing_or_waiting_for_first_batch'),
            'complete':all(counts[k]==1250 for k in KINDS) and progress.get('state')=='complete',
            'behavioral_validation':'not_run'}

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--run',type=Path,default=BASE/'work/slang/batch5000/run');p.add_argument('--write',type=Path)
    a=p.parse_args();value=report(a.run);text=json.dumps(value,ensure_ascii=False,indent=2)+'\n'
    if a.write:
        a.write.parent.mkdir(parents=True,exist_ok=True);tmp=a.write.with_suffix(a.write.suffix+'.tmp');tmp.write_text(text);tmp.replace(a.write)
    print(text,end='')
