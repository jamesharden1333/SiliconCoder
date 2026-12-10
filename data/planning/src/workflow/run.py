#!/usr/bin/env python3
"""Run the source-to-plan workflow from an external configuration."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import signal
import sys

sys.path.insert(0,str(Path(__file__).resolve().parent))
from config import load_config
from engine import STAGES, Workflow, workflow_stages


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--plan',action='store_true',help='Show resolved stages without reads from source, models, or output writes')
    parser.add_argument('--status',action='store_true')
    parser.add_argument('--until',choices=STAGES)
    args=parser.parse_args()
    config=load_config(args.config)
    if args.plan:
        print(json.dumps({'config':config,'stages':list(workflow_stages(config)),'stop_after':args.until},ensure_ascii=False,indent=2));return
    if args.status:
        path=Path(config['run_root'])/'workflow_status.json'
        print(path.read_text() if path.exists() else json.dumps({'status':'not_started','run_root':config['run_root']}));return
    if config.get('model_api') is not None:
        from execution.responses_worker import resolve_credentials
        resolve_credentials(config['model_api'])
    from stages import HANDLERS
    from run_codex_batch_plans import terminate_active
    signal.signal(signal.SIGINT, terminate_active)
    signal.signal(signal.SIGTERM, terminate_active)
    raise SystemExit(Workflow(config).run(HANDLERS,until=args.until))

if __name__=='__main__':main()
