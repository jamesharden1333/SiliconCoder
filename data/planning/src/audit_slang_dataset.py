#!/usr/bin/env python3
"""Read-only ledger/source/publication audit. No models, builds, or behavior tests.

Partial audits observe a ledger snapshot during live publication, so missing or
changing artifacts are reported explicitly; partial never means final completion.
"""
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
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sys

import validate_batch_plans as validator
from run_codex_batch_plans import validate_review

BASE = Path(__file__).resolve().parents[1]
KINDS = validator.KINDS
PRIVATE = {'ground_truth', 'mutation_strategy', 'completion_strategy', 'learning_summary',
           'material_learnings', 'coherence_rationale', 'retrieval_materials', 'semantic_review',
           'codex_provenance', 'source_evidence_windows', 'scaffold_contract', 'supporting_sources'}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_snapshot(path):
    data = path.read_bytes()
    return [json.loads(line) for line in data.splitlines() if line.strip()], digest(data)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def approved(review):
    validate_review(review)
    require(review.get('approved') is True, 'semantic review did not approve')
    require(isinstance(review.get('source'), str) and bool(review['source'].strip()), 'semantic review source absent')


def audit_record(plan, source_root, dataset, legacy):
    if not legacy:
        approved(plan.get('semantic_review', {}))
        if plan['task_type'] != 'feature_implementation':
            require(bool(plan.get('source_evidence_windows')), 'new plan lacks source evidence windows')
    normalized = validator.validate_plan(plan, source_root)
    task_id = plan['task_id']
    require(task_id not in ('.', '..') and '/' not in task_id and '\\' not in task_id, 'unsafe task ID')
    private = json.loads((dataset / 'private' / (task_id + '.json')).read_text())
    # Export normalization may derive hashes or fill a placeholder, but it must
    # never rewrite authored content. Validation metadata is recomputed separately.
    exported = validator.validate_plan(private, source_root)
    for key in set(normalized) | set(exported):
        if key not in ('validation', 'validation_status'):
            require(normalized.get(key) == exported.get(key), 'private/ledger mismatch in ' + key)
    if not legacy:
        approved(private.get('semantic_review', {}))
        require(private.get('validation', {}).get('semantic_validation') == 'codex_reviewed_not_executed',
                'export lost independent semantic review status')
    require(private.get('validation', {}).get('behavioral_validation') == 'not_run', 'incorrect behavioral validation status')
    public_dir = dataset / 'public' / task_id
    public = json.loads((public_dir / 'task.json').read_text())
    require(not (PRIVATE & set(public)), 'public task contains private planning fields')
    expected = {key: normalized[key] for key in validator.PUBLIC_FIELDS if key in normalized}
    if plan['task_type'] == 'debug':
        expected['focus_symbols'] = [{k: v for k, v in symbol.items() if k != 'declaration_line'}
                                     for symbol in normalized['focus_symbols']]
    if plan['task_type'] in ('module_implementation', 'feature_implementation'):
        expected['implementation_strategy'] = normalized['implementation_strategy']
    expected_files = {'task.json'}
    source = validator.public_source(normalized, source_root)
    if source is not None:
        filename = Path(plan['seed_file']).name
        expected['source_file'] = filename
        expected_files.add(filename)
        require((public_dir / filename).read_bytes() == source.encode('utf-8'), 'public source differs from prescribed mutation/blank')
    supports = normalized.get('supporting_sources', [])
    if supports:
        expected['supporting_source_files'] = []
        for item in supports:
            relative = (Path('supporting') / item['file_path']).as_posix()
            expected_files.add(relative)
            expected['supporting_source_files'].append({'file_path': item['file_path'], 'public_file': relative,
                                                        'source_sha256': item['source_sha256']})
            require(digest((public_dir / relative).read_bytes()) == item['source_sha256'], 'public supporting source hash mismatch')
    require(public == expected, 'public task differs from normalized public allowlist')
    # Unexpected artifacts can expose an older answer or unapproved supporting file.
    actual_files = {p.relative_to(public_dir).as_posix() for p in public_dir.rglob('*') if p.is_file()}
    require(actual_files == expected_files, 'unexpected/missing public files: ' + str(sorted(actual_files ^ expected_files)))
    return normalized


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, default=BASE / 'work/slang/batch5000/run')
    parser.add_argument('--existing', type=Path, default=BASE / 'plans/slang/sample10/private')
    parser.add_argument('--source-root', type=Path, default=BASE / 'work/slang/batch5000/source_cache')
    parser.add_argument('--legacy-source-root', type=Path, default=BASE / 'plans/slang/sample10/source_snapshots')
    parser.add_argument('--expected-per-kind', type=int, default=1250)
    parser.add_argument('--partial', action='store_true')
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    if args.expected_per_kind < 1:
        parser.error('--expected-per-kind must be positive')
    # Cache only during this snapshot audit, with a bounded number of full files.
    validator.source_text = lru_cache(maxsize=256)(validator.source_text)
    started = datetime.now(timezone.utc).isoformat()
    rows, snapshot_hash = load_snapshot(args.run / 'accepted.jsonl')
    legacy = [json.loads(path.read_text()) for path in sorted(args.existing.glob('*.json'))]
    combined = [(p, True) for p in legacy] + [(p, False) for p in rows]
    counts = Counter(p.get('task_type') for p, _ in combined)
    failures, checked, pending_legacy = [], [], []
    ids, seeds = set(), set()
    source_hashes = {}
    for plan, old in combined:
        task_id, seed = plan.get('task_id'), plan.get('seed_file')
        try:
            require(task_id not in ids, 'duplicate task ID')
            require(seed not in seeds, 'duplicate seed file')
            ids.add(task_id)
            seeds.add(seed)
            require(plan.get('task_type') in KINDS, 'unknown task kind')
            root = args.legacy_source_root if old else args.source_root
            # Verify legacy sources and structural evidence even before final
            # export. Partial may report legacy publication as still pending.
            if old and args.partial and not (args.run / 'dataset/private' / (task_id + '.json')).exists():
                normalized = validator.validate_plan(plan, root)
                pending_legacy.append(task_id)
            else:
                normalized = audit_record(plan, root, args.run / 'dataset', old)
            sha = validator.digest(validator.source_text(root, seed))
            if seed in source_hashes:
                require(source_hashes[seed] == sha, 'same seed has inconsistent source hashes')
            source_hashes[seed] = sha
            checked.append(task_id)
        except (ValueError, KeyError, TypeError, OSError, SyntaxError) as error:
            failures.append({'task_id': task_id, 'seed_file': seed, 'legacy': old, 'error': str(error)})
    exact = all(counts[k] == args.expected_per_kind for k in KINDS) and sum(counts.values()) == 4 * args.expected_per_kind
    overflow = any(counts[k] > args.expected_per_kind for k in KINDS)
    if overflow or (not args.partial and not exact):
        failures.append({'error': 'per-kind counts differ from required quotas', 'counts': dict(counts)})
    try:
        changed = digest((args.run / 'accepted.jsonl').read_bytes()) != snapshot_hash
    except OSError:
        changed = True
    if not args.partial and changed:
        failures.append({'error': 'ledger changed during final audit; rerun on a stable completed dataset'})
    report = {'started_at': started, 'finished_at': datetime.now(timezone.utc).isoformat(),
              'mode': 'partial_snapshot' if args.partial else 'final_exact',
              'ledger_snapshot_sha256': snapshot_hash, 'ledger_changed_during_audit': changed,
              'counts': {k: counts[k] for k in KINDS}, 'expected_per_kind': args.expected_per_kind,
              'new_records': len(rows), 'legacy_records': len(legacy), 'total': len(combined),
              'source_and_structure_passed': len(checked), 'failures': failures,
              'legacy_publication_pending': pending_legacy,
              'audit_passed': not failures,
              'complete': not args.partial and exact and not failures,
              'behavioral_validation': 'not_run', 'build_validation': 'not_run',
              'semantic_validation': 'existing independently recorded reviews checked; no new model review performed',
              'scope_note': 'Partial mode observes a ledger snapshot. Concurrent exports may cause transient artifact failures. No execution correctness is claimed.'}
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k: report[k] for k in ('mode', 'total', 'counts', 'audit_passed', 'complete')}, ensure_ascii=False))
    if failures:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
