#!/usr/bin/env python3
"""Inventory source evidence; eligibility is mechanical, never semantic routing."""
from __future__ import annotations
# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from batch_source_cache import SourceUnavailable, _read_remote
from pathlib import Path

SOURCE_EXTENSIONS = {'.v', '.sv', '.svh', '.vh', '.cpp', '.cc', '.cxx', '.c', '.h', '.hpp', '.hh', '.py', '.rs', '.vhd', '.vhdl', '.js', '.ts', '.sh', '.tcl'}


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--summaries', type=Path, default=Path('work/slang/summaries.jsonl'))
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--existing-plans', type=Path, default=Path('plans/slang/sample10/private'))
    parser.add_argument('--draft', type=Path, default=Path('work/slang/assignments.heuristic-draft.jsonl'))
    parser.add_argument('--output', type=Path, default=Path('work/slang/batch5000'))
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--source-timeout', type=float, default=15)
    parser.add_argument('--verify-source', action='store_true', help='Opt-in full source reads; avoid on unhealthy network mounts')
    args = parser.parse_args()
    summaries = read_jsonl(args.summaries)
    drafts = {r['file_path']: r for r in read_jsonl(args.draft)} if args.draft.exists() else {}
    existing = [json.loads(p.read_text()) for p in sorted(args.existing_plans.glob('*.json'))]
    used_paths = {r['seed_file'] for r in existing}
    used_hashes = {r['source_sha256'] for r in summaries if r['file_path'] in used_paths}
    root = args.source_root.resolve()

    def inspect(item):
        index, row = item
        path = Path(row['file_path'])
        entry = {
            'source_index': index, 'source_id': f'slang_{index:05d}',
            'seed_id': 'seed_' + hashlib.sha256(row['file_path'].encode()).hexdigest()[:16],
            'file_path': row['file_path'], 'function_summary': row['function_summary'],
            'summary_model': row.get('summary_model'),
            'source_sha256': row['source_sha256'],
            'file_extension': path.suffix.lower(), 'repository': path.parts[0],
            'review_status': 'pending_codex_review', 'selected_for_task': None,
            'source_visibility_status': 'not_rechecked', 'source_lines': None,
            'source_bytes': row.get('source_bytes'),
            'functional_classification': None,
            'path_flags': [flag for flag in ('test', 'tests', 'testbench', 'include', 'third_party', 'vendor', 'generated') if flag in path.parts],
        }
        draft = drafts.get(str(path))
        entry['classification_draft'] = ({'cluster_id': draft.get('cluster_id'), 'cluster_name': draft.get('cluster_name'), 'reviewed': False, 'provenance': 'existing_heuristic_draft_not_semantic_evidence'} if draft else None)
        reasons = []
        if str(path) in used_paths: reasons.append('existing_plan_seed')
        elif row['source_sha256'] in used_hashes: reasons.append('duplicate_existing_plan_source')
        if not args.verify_source:
            if row.get('source_bytes', 0) < 128: reasons.append('below_minimum_source_bytes')
            if path.suffix.lower() not in SOURCE_EXTENSIONS: reasons.append('non_source_extension')
            entry['exclusion_reasons'] = reasons
            return entry
        try:
            if path.is_absolute() or '..' in path.parts: raise ValueError('path_outside_source_root')
            resolved = root / path
            raw = _read_remote(resolved, args.source_timeout)
            source = raw.decode('utf-8')
            entry['source_visibility_status'] = 'read_verified'
            entry.update(source_bytes=len(raw), source_lines=len(source.splitlines()), nonblank_lines=sum(bool(s.strip()) for s in source.splitlines()), actual_sha256=hashlib.sha256(raw).hexdigest())
            if entry['actual_sha256'] != row['source_sha256']: reasons.append('hash_mismatch')
            if '\x00' in source: reasons.append('binary_source')
            if len(raw) < 128 or entry['nonblank_lines'] < 8: reasons.append('below_minimum_visible_source')
            if path.suffix.lower() not in SOURCE_EXTENSIONS: reasons.append('non_source_extension')
            # This flag records only a textual fact; it cannot certify an implementation.
            entry['contains_noncomment_lines'] = any(s.strip() and not s.lstrip().startswith(('//', '/*', '*', '*/', '#', '--')) for s in source.splitlines())
            if not entry['contains_noncomment_lines']: reasons.append('no_visible_noncomment_lines')
        except (OSError, UnicodeError, ValueError, SourceUnavailable) as exc:
            reasons.append(type(exc).__name__ + ':' + str(exc))
        entry['exclusion_reasons'] = reasons
        return entry

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        entries = list(pool.map(inspect, enumerate(summaries)))
    seen = {}
    for entry in entries:
        digest = entry['source_sha256']
        if not entry['exclusion_reasons']:
            if digest in seen:
                entry['exclusion_reasons'].append('duplicate_source_hash')
                entry['duplicate_of_source_index'] = seen[digest]
            else: seen[digest] = entry['source_index']
        entry['candidate_eligible'] = not entry['exclusion_reasons']
    candidates = [e for e in entries if e['candidate_eligible']]
    report = {
        'summary_count': len(entries), 'source_root': str(root),
        'source_verification_mode': 'full_read' if args.verify_source else 'metadata_only_deferred_verification',
        'source_verified_count': sum(e['source_visibility_status'] == 'read_verified' for e in entries),
        'existing_plan_count': len(existing), 'existing_plan_counts': dict(Counter(p['task_type'] for p in existing)),
        'candidate_count': len(candidates), 'candidate_unique_source_hashes': len({e['source_sha256'] for e in candidates}),
        'candidate_counts_by_extension': dict(Counter(e['file_extension'] for e in candidates)),
        'candidate_counts_by_repository': dict(Counter(e['repository'] for e in candidates)),
        'exclusion_counts': dict(Counter(reason for e in entries for reason in e['exclusion_reasons'])),
        'at_least_5000_mechanical_candidates': len(candidates) >= 5000,
        'semantically_reviewed_candidates': 0,
        'limitations': ['Default metadata-only inventory defers source visibility, line count and current hash checks to per-plan processing.', 'Mechanical filtering does not certify a meaningful implementation or suitability for any task.', 'All classification drafts are unreviewed; Codex must classify and route each selected seed.', 'source_index is the zero-based position in the original summaries JSONL.', 'Exact-byte hash deduplication does not detect renamed or near-identical implementations.'],
        'candidate_thresholds': {'minimum_bytes':128, 'minimum_nonblank_lines':8 if args.verify_source else None},
    }
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / 'inventory.jsonl').open('w') as handle:
        for entry in entries: handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    with (args.output / 'candidates.jsonl').open('w') as handle:
        for entry in candidates: handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
    (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
