#!/usr/bin/env python3
"""Summarize recorded Codex CLI token usage for a bounded run window."""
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
import json
from pathlib import Path


TOKEN_KEYS = (
    'input_tokens',
    'cached_input_tokens',
    'cache_write_input_tokens',
    'output_tokens',
    'reasoning_output_tokens',
)


def attempt_dimensions(status_path: Path, jobs_root: Path) -> tuple[str, str]:
    job_name = status_path.relative_to(jobs_root).parts[0]
    if job_name.startswith('review-planning-'):
        stage = 'semantic_review'
    elif job_name.startswith('planning-'):
        stage = 'planning'
    else:
        stage = 'other'
    task_type = next((kind for kind in (
        'code_completion', 'feature_implementation', 'module_implementation', 'debug'
    ) if kind in job_name), 'unknown')
    return stage, task_type


def estimate_cost(tokens: Counter, args: argparse.Namespace) -> float:
    input_tokens = tokens['input_tokens']
    cached_tokens = min(input_tokens, tokens['cached_input_tokens'])
    uncached_tokens = input_tokens - cached_tokens
    return (
        uncached_tokens * args.input_per_million
        + cached_tokens * args.cached_input_per_million
        + tokens['cache_write_input_tokens'] * args.cache_write_per_million
        + tokens['output_tokens'] * args.output_per_million
    ) / 1_000_000


def summarize_groups(attempts: list[dict], dimension: str, args: argparse.Namespace) -> dict:
    groups = {}
    for attempt in attempts:
        key = attempt[dimension]
        group = groups.setdefault(key, {'attempts': 0, 'attempts_with_usage': 0,
                                        'states': Counter(), 'tokens': Counter()})
        group['attempts'] += 1
        group['states'][attempt['state']] += 1
        if attempt['usage'] is not None:
            group['attempts_with_usage'] += 1
            group['tokens'].update({key: int(attempt['usage'].get(key, 0) or 0) for key in TOKEN_KEYS})
    return {
        key: {
            'attempts': group['attempts'],
            'attempts_with_usage': group['attempts_with_usage'],
            'attempt_states': dict(group['states']),
            'tokens': dict(group['tokens']),
            'official_standard_equivalent_usd_observed_usage': round(estimate_cost(group['tokens'], args), 6),
        }
        for key, group in sorted(groups.items())
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--jobs', type=Path, required=True)
    parser.add_argument('--since-epoch', type=float, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default='gpt-5.6-sol')
    parser.add_argument('--input-per-million', type=float, default=4.0)
    parser.add_argument('--cached-input-per-million', type=float, default=0.4)
    parser.add_argument('--cache-write-per-million', type=float, default=5.0)
    parser.add_argument('--output-per-million', type=float, default=20.0)
    args = parser.parse_args()

    attempts = []
    totals = Counter()
    states = Counter()
    for status_path in args.jobs.glob('*/*/attempt-*.status.json'):
        try:
            status = json.loads(status_path.read_text())
        except (OSError, ValueError):
            continue
        if float(status.get('started_at', 0)) < args.since_epoch:
            continue
        states[status.get('state', 'unknown')] += 1
        events_path = status_path.with_name(status_path.name.replace('.status.json', '.events.jsonl'))
        usage = None
        if events_path.exists():
            for line in events_path.read_text(errors='replace').splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('type') == 'turn.completed' and isinstance(event.get('usage'), dict):
                    usage = event['usage']
        if usage is not None:
            for key in TOKEN_KEYS:
                totals[key] += int(usage.get(key, 0) or 0)
        stage, task_type = attempt_dimensions(status_path, args.jobs)
        attempts.append({
            'status_file': str(status_path),
            'state': status.get('state'),
            'started_at': status.get('started_at'),
            'usage_recorded': usage is not None,
            'usage': usage,
            'stage': stage,
            'task_type': task_type,
        })

    estimated = estimate_cost(totals, args)
    with_usage = sum(item['usage_recorded'] for item in attempts)
    report = {
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'since_epoch': args.since_epoch,
        'model_from_local_codex_config': args.model,
        'provider_billing': 'custom_provider_unknown',
        'attempts': len(attempts),
        'attempt_states': dict(states),
        'attempts_with_usage': with_usage,
        'usage_coverage': with_usage / len(attempts) if attempts else 1.0,
        'tokens': dict(totals),
        'official_standard_equivalent_usd_observed_usage': round(estimated, 6),
        'by_stage': summarize_groups(attempts, 'stage', args),
        'by_task_type': summarize_groups(attempts, 'task_type', args),
        'official_rates_usd_per_million_tokens': {
            'uncached_input': args.input_per_million,
            'cached_input': args.cached_input_per_million,
            'cache_write_input': args.cache_write_per_million,
            'output': args.output_per_million,
        },
        'cost_scope_note': (
            'Equivalent estimate for attempts with recorded turn.completed usage. '
            'It is not the custom provider invoice; missing usage makes it a lower bound.'
        ),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
