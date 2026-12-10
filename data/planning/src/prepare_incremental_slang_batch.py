#!/usr/bin/env python3
"""Create an auditable incremental batch baseline and repair derived material hashes."""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import time

from run_codex_batch_plans import KINDS, atomic_json, write_rows


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--existing', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--add-per-kind', type=int, default=125)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

    accepted_path = args.run / 'accepted.jsonl'
    baseline_path = args.output / 'baseline_accepted.jsonl'
    if baseline_path.exists():
        raise SystemExit(f'baseline already exists: {baseline_path}')
    shutil.copy2(accepted_path, baseline_path)
    rows = [json.loads(line) for line in accepted_path.read_text().splitlines() if line.strip()]
    legacy = [json.loads(path.read_text()) for path in sorted(args.existing.glob('*.json'))]
    repairs = []
    for plan in rows:
        if plan.get('task_type') != 'feature_implementation':
            continue
        authoritative = {m['material_id']: m['source_sha256'] for m in plan.get('retrieval_materials', [])}
        changed = False
        for learning in plan.get('material_learnings', []):
            supplied = learning.get('source_sha256')
            expected = authoritative.get(learning.get('material_id'))
            if supplied is not None and supplied != expected:
                repairs.append({
                    'task_id': plan['task_id'],
                    'material_id': learning['material_id'],
                    'old_source_sha256': supplied,
                    'new_source_sha256': expected,
                })
                learning['source_sha256'] = expected
                changed = True
        if changed:
            private_path = args.run / 'dataset/private' / (plan['task_id'] + '.json')
            backup = args.output / 'private_before_hash_repair' / private_path.name
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(private_path, backup)
            private = json.loads(private_path.read_text())
            private_authoritative = {m['material_id']: m['source_sha256'] for m in private['retrieval_materials']}
            for learning in private['material_learnings']:
                if learning.get('source_sha256') is not None:
                    learning['source_sha256'] = private_authoritative[learning['material_id']]
            atomic_json(private_path, private)
    write_rows(accepted_path, rows)

    counts = Counter(plan['task_type'] for plan in [*legacy, *rows])
    targets = {kind: counts[kind] + args.add_per_kind for kind in KINDS}
    atomic_json(args.output / 'target_counts.json', targets)
    write_rows(args.output / 'baseline_ids.jsonl', ({'task_id': p['task_id'], 'task_type': p['task_type'],
                                                     'seed_file': p['seed_file']} for p in [*legacy, *rows]))
    started = time.time()
    manifest = {
        'created_at': datetime.now(timezone.utc).isoformat(),
        'usage_since_epoch': started,
        'requested_new_records': args.add_per_kind * len(KINDS),
        'requested_new_per_kind': args.add_per_kind,
        'baseline_counts': {kind: counts[kind] for kind in KINDS},
        'target_counts': targets,
        'baseline_total': sum(counts.values()),
        'target_total': sum(targets.values()),
        'baseline_accepted_sha256_before_repairs': sha256(baseline_path),
        'accepted_sha256_after_derived_hash_repairs': sha256(accepted_path),
        'derived_hash_repairs': len(repairs),
        'behavioral_validation': 'not_run',
        'classification_note': 'The full remaining candidate pool was already classified and task-selected by Codex.',
    }
    atomic_json(args.output / 'run_manifest.json', manifest)
    atomic_json(args.output / 'derived_hash_repairs.json', {'repairs': repairs})
    print(json.dumps(manifest, ensure_ascii=False))


if __name__ == '__main__':
    main()
