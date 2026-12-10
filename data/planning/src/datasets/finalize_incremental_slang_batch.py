#!/usr/bin/env python3
"""Export and audit the exact records added after an incremental baseline."""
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

from audit_slang_dataset import audit_record
from run_codex_batch_plans import KINDS, atomic_json, write_rows


def read_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True)
    parser.add_argument('--baseline-ids', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--expected-per-kind', type=int, default=125)
    args = parser.parse_args()

    current = read_rows(args.run / 'accepted.jsonl')
    baseline = read_rows(args.baseline_ids)
    baseline_ids = {row['task_id'] for row in baseline}
    baseline_seeds = {row['seed_file'] for row in baseline}
    require(len(baseline_ids) == len(baseline), 'duplicate task ID in baseline')
    require(len(baseline_seeds) == len(baseline), 'duplicate seed file in baseline')

    delta = [row for row in current if row['task_id'] not in baseline_ids]
    counts = Counter(row.get('task_type') for row in delta)
    expected_total = args.expected_per_kind * len(KINDS)
    require(len(delta) == expected_total,
            f'increment contains {len(delta)} records, expected {expected_total}')
    require(all(counts[kind] == args.expected_per_kind for kind in KINDS),
            f'increment category counts do not match: {dict(counts)}')

    task_ids = [row['task_id'] for row in delta]
    seeds = [row['seed_file'] for row in delta]
    require(len(set(task_ids)) == len(task_ids), 'duplicate incremental task ID')
    require(len(set(seeds)) == len(seeds), 'duplicate incremental seed file')
    require(not (set(seeds) & baseline_seeds), 'increment reuses a baseline seed file')

    normalized = []
    public_rows = []
    artifacts = []
    for row in delta:
        plan = audit_record(row, args.source_root, args.run / 'dataset', legacy=False)
        normalized.append(plan)
        task_id = plan['task_id']
        private_path = args.run / 'dataset/private' / f'{task_id}.json'
        public_path = args.run / 'dataset/public' / task_id / 'task.json'
        public_rows.append(json.loads(public_path.read_text()))
        artifacts.append({
            'task_id': task_id,
            'task_type': plan['task_type'],
            'seed_file': plan['seed_file'],
            'private_plan': str(private_path.resolve()),
            'public_task': str(public_path.resolve()),
            'private_sha256': sha256(private_path),
            'public_task_sha256': sha256(public_path),
        })

    args.output.mkdir(parents=True, exist_ok=True)
    records_path = args.output / 'records.jsonl'
    public_records_path = args.output / 'public_records.jsonl'
    manifest_path = args.output / 'artifact_manifest.jsonl'
    write_rows(records_path, normalized)
    write_rows(public_records_path, public_rows)
    write_rows(manifest_path, artifacts)

    report = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'baseline_records': len(baseline),
        'incremental_records': len(delta),
        'counts': {kind: counts[kind] for kind in KINDS},
        'expected_per_kind': args.expected_per_kind,
        'unique_task_ids': len(set(task_ids)),
        'unique_seed_files': len(set(seeds)),
        'baseline_overlap_task_ids': 0,
        'baseline_overlap_seed_files': 0,
        'source_structure_and_publication_passed': len(normalized),
        'semantic_validation': 'independent Codex reviews recorded and checked',
        'behavioral_validation': 'not_run',
        'build_validation': 'not_run',
        'audit_passed': True,
        'records_sha256': sha256(records_path),
        'public_records_sha256': sha256(public_records_path),
        'artifact_manifest_sha256': sha256(manifest_path),
    }
    atomic_json(args.output / 'incremental_audit.json', report)
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
