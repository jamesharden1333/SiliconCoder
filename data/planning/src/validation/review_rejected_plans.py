#!/usr/bin/env python3
"""Independently re-review rejected plans; never modify the live planning ledger."""
from __future__ import annotations
# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from batch_plan_packets import build_review_prompt, SOURCE_CACHE
from planner_common import source_packet
from run_codex_batch_plans import BASE, load_rows, run_codex_job, validate_review, write_rows, atomic_json
from validate_batch_plans import validate_plan


def evidence_packet(plan, root):
    """Rebuild evidence for the exact recorded sources, never retrieve new ones."""
    def packet(metadata):
        text = (root / metadata['file_path']).read_bytes().decode('utf-8')
        item = source_packet(root, metadata, max(len(text), 1))
        for key in ('material_id', 'relation_to_anchor'):
            if key in metadata:
                item[key] = metadata[key]
        for segment in item['source_excerpt']['segments']:
            segment['numbered_lines'] = ''.join(f'{i}: {line}' for i, line in enumerate(
                segment.pop('text').splitlines(keepends=True), segment['line_start']))
        return item
    result = {'seed_file': plan['seed_file'], 'task_type': plan['task_type']}
    if plan['task_type'] == 'feature_implementation':
        result['materials'] = [packet(m) for m in plan['retrieval_materials']]
    else:
        result['seed'] = packet({'file_path': plan['seed_file'],
                                 'source_sha256': plan['ground_truth']['source_sha256'],
                                 'cluster_id': plan.get('cluster_id'), 'cluster_name': plan.get('cluster_name')})
        if plan.get('supporting_sources'):
            result['supporting_sources'] = [packet(m) for m in plan['supporting_sources']]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rejections', type=Path, required=True)
    parser.add_argument('--routing', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--match', action='append', default=[])
    parser.add_argument('--seed-file', action='append', default=[])
    parser.add_argument('--state', action='append', default=[], help='Only select rejection rows with these states')
    parser.add_argument('--source-root', type=Path, default=SOURCE_CACHE)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--timeout', type=int, default=1200)
    parser.add_argument('--retries', type=int, default=1)
    parser.add_argument('--codex', default='codex')
    args = parser.parse_args()
    if args.workers < 1:
        parser.error('--workers must be positive')
    if not args.match and not args.seed_file:
        parser.error('explicit --match or --seed-file required')
    require_safe_output = args.output.resolve() != args.rejections.parent.resolve()
    if not require_safe_output:
        parser.error('--output must differ from the live rejections directory')
    routes = {r['file_path']: r for r in load_rows(args.routing)}
    chosen = {}
    for rejected in load_rows(args.rejections):
        path = rejected.get('seed_file')
        if args.state and rejected.get('state') not in args.state:
            continue
        reason = json.dumps(rejected.get('reason'), ensure_ascii=False)
        if path in args.seed_file or any(term in reason for term in args.match):
            chosen[path] = rejected
    missing = set(args.seed_file) - set(chosen)
    if missing:
        parser.error('requested rejected seeds not found: ' + ', '.join(sorted(missing)))
    args.output.mkdir(parents=True, exist_ok=True)
    accepted = {p['seed_file']: p for p in load_rows(args.output / 'approved.jsonl')} if (args.output / 'approved.jsonl').exists() else {}
    rejected_output = {p['seed_file']: p for p in load_rows(args.output / 'rejected.jsonl')} if (args.output / 'rejected.jsonl').exists() else {}
    def review(row):
        path = row['seed_file']
        original = deepcopy(row.get('raw_plan'))
        try:
            if not isinstance(original, dict):
                raise ValueError('rejection has no concrete raw_plan to review')
            if path not in routes:
                raise ValueError('seed absent from routing ledger')
            plan = validate_plan(original, args.source_root)
            evidence = evidence_packet(plan, args.source_root)
            # Prior decisions must not anchor the independent source review.
            previous_review = plan.pop('semantic_review', None)
            prompt = build_review_prompt([plan], [evidence])
            job = {'key': 'review-rejected-' + hashlib.sha256(path.encode()).hexdigest()[:16],
                   'prompt': prompt, 'response_key': 'decisions', 'expected_paths': [path]}
            result = run_codex_job(job, root=args.output, codex=args.codex,
                                   timeout=args.timeout, retries=args.retries)
            if 'error' in result:
                raise ValueError('Codex review failed: ' + str(result['error']))
            decision = result['response']['decisions'][0]
            validate_review(decision)
            provenance = {key: result[key] for key in ('key', 'engine', 'prompt_sha256', 'completed_at', 'attempt', 'transport_status')}
            plan['semantic_review'] = {**decision, 'source': 'independent_codex_exec', 'codex_provenance': provenance}
            plan['re_review_provenance'] = {'original_rejection_reason': row.get('reason'),
                                          'previous_semantic_review': previous_review,
                                          'planning_semantics_unchanged': True}
            if not decision['approved']:
                return False, {'seed_file': path, 'task_type': plan['task_type'], 'state': 'semantic_rejected',
                               'reason': decision['issues'], 'raw_plan': plan}
            plan['validation']['semantic_validation'] = 'codex_reviewed_not_executed'
            plan['validation_status'] = 'source_and_structure_validated_codex_reviewed_not_executed'
            return True, plan
        except (ValueError, KeyError, TypeError, OSError, SyntaxError) as error:
            return False, {'seed_file': path, 'state': 're_review_failed', 'reason': str(error),
                           'original_rejection_reason': row.get('reason'), 'raw_plan': original}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = {pool.submit(review, row): path for path, row in chosen.items()}
        for future in as_completed(pending):
            ok, value = future.result()
            (accepted if ok else rejected_output)[pending[future]] = value
            (rejected_output if ok else accepted).pop(pending[future], None)
            write_rows(args.output / 'approved.jsonl', accepted.values())
            write_rows(args.output / 'rejected.jsonl', rejected_output.values())
            print(json.dumps({'seed_file': pending[future], 'approved': ok}, ensure_ascii=False), flush=True)
    atomic_json(args.output / 'report.json', {'selected': len(chosen), 'approved': len(accepted),
                'rejected': len(rejected_output), 'live_ledger_modified': False,
                'behavioral_validation': 'not_run', 'build_validation': 'not_run'})


if __name__ == '__main__':
    main()
