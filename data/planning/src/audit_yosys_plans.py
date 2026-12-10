#!/usr/bin/env python3
"""Deterministic read-only Yosys plan audit; never runs a model or a build."""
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

from audit_slang_dataset import audit_record, approved, require
from validate_batch_plans import KINDS


def sha(data):
    return hashlib.sha256(data).hexdigest()


def audit_yosys_record(plan, source_root, dataset):
    """Keep full publication checks; explicitly validate optional review state."""
    if plan['task_type'] != 'feature_implementation':
        require(bool(plan.get('source_evidence_windows')), 'new plan lacks source evidence windows')
    # legacy=True only disables the mandatory-review gate in the shared audit.
    # It still validates source, GT, normalized private equality, public fields,
    # transformed source/support files and behavioral status.
    normalized = audit_record(plan, source_root, dataset, True)
    private = json.loads((dataset / 'private' / (plan['task_id'] + '.json')).read_text())
    for label, record in (('ledger', plan), ('private', private)):
        if 'semantic_review' in record:
            approved(record['semantic_review'])
            semantic = 'codex_reviewed_not_executed'
            status = 'source_and_structure_validated_codex_reviewed_not_executed'
        else:
            semantic = 'not_run'
            status = 'source_and_structure_checked; behavioral_and_semantic_validation_not_run'
        require(record.get('validation', {}).get('semantic_validation') == semantic,
                label + ' semantic validation status inconsistent with review presence')
        require(record.get('validation_status') == status,
                label + ' validation_status inconsistent with review presence')
        require(record.get('validation', {}).get('behavioral_validation') == 'not_run',
                label + ' incorrect behavioral validation status')
    return normalized


def audit(rows, source_root, dataset, *, quota=1250, partial=False):
    """Audit a captured ledger; source uniqueness means byte-identical seed content."""
    failures, warnings = [], []
    counts = Counter()
    seen = {key: {} for key in ('task_id', 'seed_id', 'seed_file', 'source_sha256')}
    checked = 0
    for index, plan in enumerate(rows):
        task_id = plan.get('task_id') if isinstance(plan, dict) else None
        try:
            if not isinstance(plan, dict):
                raise ValueError('record must be an object')
            kind = plan.get('task_type')
            if kind not in KINDS:
                raise ValueError('unknown task_type')
            counts[kind] += 1
            if plan.get('software') != 'yosys':
                raise ValueError('software must be yosys')
            for key in ('task_id', 'seed_id', 'seed_file'):
                value = plan.get(key)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError('missing ' + key)
                if value in seen[key]:
                    raise ValueError(f'duplicate {key}: first record {seen[key][value]}')
                seen[key][value] = index
            seed = Path(plan['seed_file'])
            root = source_root.resolve()
            path = (root / seed).resolve()
            if seed.is_absolute() or '..' in seed.parts or not path.is_relative_to(root):
                raise ValueError('unsafe source path')
            source_hash = sha(path.read_bytes())
            if source_hash in seen['source_sha256']:
                raise ValueError(f'duplicate source content: first record {seen["source_sha256"][source_hash]}')
            seen['source_sha256'][source_hash] = index
            if plan.get('source_sha256') not in (None, source_hash):
                raise ValueError('top-level source hash mismatch')
            normalized = audit_yosys_record(plan, source_root, dataset)
            # Exact public allowlist and transformed source are checked above.
            # Catch duplicated long answers in other retained source regions or
            # prose, including supporting files; short expressions are ambiguous.
            gt = normalized.get('ground_truth', {})
            excerpts = [gt.get('correct_code_excerpt', '')]
            excerpts += [m.get('correct_code_excerpt', '') for m in gt.get('mutations', [])]
            public_dir = dataset / 'public' / task_id
            texts = []
            for file in public_dir.rglob('*'):
                if file.is_file():
                    if file.suffix == '.json':
                        texts.append(json.dumps(json.loads(file.read_text()), ensure_ascii=False))
                        def strings(obj):
                            if isinstance(obj, str):
                                yield obj
                            elif isinstance(obj, dict):
                                for value in obj.values(): yield from strings(value)
                            elif isinstance(obj, list):
                                for value in obj: yield from strings(value)
                        texts.extend(strings(json.loads(file.read_text())))
                    else:
                        texts.append(file.read_text(errors='replace'))
            for excerpt in excerpts:
                if len([line for line in excerpt.splitlines() if line.strip()]) >= 8:
                    if any(excerpt.strip() in text for text in texts):
                        raise ValueError('complete long GT excerpt remains in public artifact')
            if kind == 'debug':
                warnings.append({'task_id': task_id, 'code': 'short_mutation_leakage_requires_semantic_review',
                                 'note': 'Exact short expressions can occur legitimately elsewhere; prose answer disclosure is not decidable by this audit.'})
            checked += 1
        except (ValueError, KeyError, TypeError, OSError, SyntaxError, UnicodeError) as error:
            failures.append({'index': index, 'task_id': task_id, 'error': str(error)})
    for kind in KINDS:
        if counts[kind] > quota or (not partial and counts[kind] != quota):
            failures.append({'task_type': kind, 'error': 'quota mismatch', 'actual': counts[kind], 'expected': quota})
    return {'mode': 'partial' if partial else 'final', 'total': len(rows),
            'counts': {k: counts[k] for k in KINDS}, 'expected_per_kind': quota,
            'records_passed': checked, 'failures': failures, 'warnings': warnings,
            'audit_passed': not failures, 'complete': not partial and not failures,
            'behavioral_validation': 'not_run', 'build_validation': 'not_run',
            'scope': 'Deterministic source/schema/publication checks and recorded review gate only; no new semantic review or execution claim.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run', type=Path, required=True, help='directory containing accepted.jsonl and dataset/')
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--expected-per-kind', type=int, default=1250)
    parser.add_argument('--partial', action='store_true')
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    if args.expected_per_kind < 1 or args.expected_per_kind > 1250:
        parser.error('expected-per-kind must be between 1 and 1250')
    ledger = args.run / 'accepted.jsonl'
    # The only write is the separate audit report, never a dataset/ledger file.
    report_path = args.report.resolve()
    if report_path == ledger.resolve() or report_path.is_relative_to((args.run / 'dataset').resolve()) or report_path.is_relative_to(args.source_root.resolve()):
        parser.error('report must not overwrite ledger, dataset, or source cache')
    data = ledger.read_bytes()
    rows = [json.loads(line) for line in data.splitlines() if line.strip()]
    report = audit(rows, args.source_root, args.run / 'dataset', quota=args.expected_per_kind, partial=args.partial)
    report['ledger_snapshot_sha256'] = sha(data)
    report['ledger_changed_during_audit'] = ledger.read_bytes() != data
    report['timestamp_utc'] = datetime.now(timezone.utc).isoformat()
    if report['ledger_changed_during_audit'] and not args.partial:
        report['failures'].append({'error': 'ledger changed during final audit'})
        report['audit_passed'] = report['complete'] = False
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k: report[k] for k in ('total', 'counts', 'audit_passed', 'complete')}))
    return 0 if report['audit_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
