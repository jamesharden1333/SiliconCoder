#!/usr/bin/env python3
"""Resumable model routing/planning (Responses API or legacy Codex CLI). Semantic content is never synthesized here."""
from __future__ import annotations
# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import ast
import re
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
import hashlib
import json
import os
from pathlib import Path
import signal
import threading

ACTIVE_PROCESSES = set()
ACTIVE_LOCK = threading.Lock()
STOPPING = threading.Event()

def terminate_active(signum, frame):
    STOPPING.set()
    with ACTIVE_LOCK:
        for proc in list(ACTIVE_PROCESSES):
            try: os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError: pass
    raise SystemExit(128 + signum)

import subprocess
import time
from execution.invalid_generation_policy import response_error_details

KINDS = ('debug', 'code_completion', 'module_implementation', 'feature_implementation')
BASE = Path(__file__).resolve().parents[2]


def load_rows(path):
    path = Path(path)
    if path.suffix == '.jsonl':
        return [json.loads(s) for s in path.read_text().splitlines() if s.strip()]
    value = json.loads(path.read_text())
    return value if isinstance(value, list) else value.get('rows', value.get('plans', []))


def validate_routing(decision, taxonomy_rows=None, requested_task_type=None):
    if taxonomy_rows is None:
        from batch_plan_packets import TAXONOMY
        taxonomy_rows = TAXONOMY
    taxonomy = {r['cluster_id']: r['cluster_name'] for r in taxonomy_rows}
    if not isinstance(decision.get('is_suitable'), bool): raise ValueError('is_suitable must be boolean')
    cluster = decision.get('cluster_id')
    if cluster not in taxonomy:
        if cluster != 'unassigned' or decision['is_suitable']: raise ValueError('unknown classification')
    elif decision.get('cluster_name') != taxonomy[cluster]: raise ValueError('classification name mismatch')
    if decision['is_suitable'] and decision.get('selected_for_task') not in KINDS: raise ValueError('invalid task kind')
    if decision['is_suitable'] and requested_task_type is not None and decision.get('selected_for_task') != requested_task_type:
        raise ValueError('targeted routing selected the wrong task kind')
    if os.environ.get('WORKFLOW_BENCH_V3_ROOT') and decision.get('is_suitable') and decision.get('selected_for_task') != 'debug' and 'benchmark' in decision:
        from bench_v3_multi import check_benchmark
        check_benchmark(decision['benchmark'])
    score = decision.get('task_selection_score')
    if not isinstance(score, (int,float)) or isinstance(score,bool) or not 0 <= score <= 100: raise ValueError('invalid score')
    if not isinstance(decision.get('reason'), str) or not decision['reason'].strip(): raise ValueError('missing routing reason')
    if decision['is_suitable'] and (not isinstance(decision.get('selection_reason'), str) or not decision['selection_reason'].strip()): raise ValueError('missing task selection reason')
    filter_reasons = decision.get('filter_reasons')
    evidence = decision.get('routing_evidence')
    if not isinstance(filter_reasons, list) or any(not isinstance(x, str) or not x.strip() for x in filter_reasons): raise ValueError('invalid filter reasons')
    if not isinstance(evidence, list) or any(not isinstance(x, str) or not x.strip() for x in evidence): raise ValueError('invalid routing evidence')
    if 'suitable_task_types' in decision:
        suitable = decision['suitable_task_types']
        if not isinstance(suitable, list) or any(k not in KINDS for k in suitable): raise ValueError('invalid suitable task kinds')
        if decision['is_suitable'] and decision['selected_for_task'] not in suitable: raise ValueError('chosen kind is not marked suitable')
        if not decision['is_suitable'] and suitable: raise ValueError('rejected source cannot have suitable task kinds')
    if decision['is_suitable']:
        if filter_reasons or score < 70 or len(evidence) < 2: raise ValueError('suitable routing lacks required evidence')
        if decision.get('quality') not in {'high', 'medium', 'low'}: raise ValueError('suitable routing missing quality')
    else:
        if decision.get('selected_for_task') is not None or decision.get('suitable_task_types') not in (None, []): raise ValueError('rejected routing selects a task')
        if score != 0 or decision.get('quality') not in (None, 'low'): raise ValueError('rejected routing must have zero score')
        if not filter_reasons: raise ValueError('rejected routing missing filter reason')


def partition_routing(value, job):
    """Keep valid unique requested records; reject ambiguous duplicates individually."""
    records = value.get('decisions')
    if not isinstance(records, list): raise ValueError('missing decisions list')
    grouped = {}
    unexpected = []
    for record in records:
        path = record.get('file_path') if isinstance(record, dict) else None
        if not isinstance(path, str) or path not in job['expected_paths']:
            unexpected.append(path)
            continue
        grouped.setdefault(path, []).append(record)
    accepted, errors = [], {}
    for path in job['expected_paths']:
        matches = grouped.get(path, [])
        if len(matches) != 1:
            errors[path] = 'missing record' if not matches else 'duplicate records'
            continue
        try:
            validate_routing(matches[0], job.get('taxonomy'), job.get('requested_task_type'))
        except (ValueError, TypeError, KeyError) as exc:
            errors[path] = str(exc)
        else:
            accepted.append(matches[0])
    return accepted, errors, unexpected


def validate_review(decision):
    if not isinstance(decision.get('approved'), bool): raise ValueError('review approval must be boolean')
    issues = decision.get('issues')
    if not isinstance(issues, list) or any(not isinstance(x,str) or not x.strip() for x in issues): raise ValueError('review issues must be nonempty strings in an array')
    if not isinstance(decision.get('evidence_summary'), str) or not decision['evidence_summary'].strip(): raise ValueError('review evidence is empty')
    if decision['approved'] and issues: raise ValueError('approved review has unresolved issues')


def validate_job_response(value, job):
    expected=job['response_key']
    if not isinstance(value,dict) or not isinstance(value.get(expected),list):raise ValueError('missing response records')
    if any(not isinstance(r, dict) for r in value[expected]):raise ValueError('response records must be objects')
    paths=[r.get('file_path' if expected=='decisions' else 'seed_file') for r in value[expected]]
    if any(not isinstance(p, str) for p in paths):raise ValueError('response record paths must be strings')
    if len(paths)!=len(set(paths)) or set(paths)!=set(job['expected_paths']):
        from collections import Counter
        details = {'missing_paths': sorted(set(job['expected_paths']) - set(paths)),
                   'unexpected_paths': sorted(set(paths) - set(job['expected_paths'])),
                   'duplicate_paths': sorted(p for p, n in Counter(paths).items() if n > 1)}
        raise ValueError('response membership mismatch: ' + json.dumps(details, ensure_ascii=False))
    for record in value[expected]:
        if job['key'].startswith('routing-'):validate_routing(record, job.get('taxonomy'), job.get('requested_task_type'))
        elif job['key'].startswith('review-'):validate_review(record)


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


def write_rows(path, rows):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    with tmp.open('w') as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + '\n')
    tmp.replace(path)


def parse_response(text):
    text = text.strip()
    if text.startswith('```') and '\n' in text:
        text = text.split('\n', 1)[1].rsplit('```', 1)[0].strip()
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('Model final message must be a JSON object')
    from bench_v3_adapter import normalize
    return normalize(value)


@lru_cache(maxsize=1)
def transport_overrides():
    config=Path(os.environ.get('CODEX_HOME',str(Path.home()/'.codex')))/'config.toml'
    if not config.exists():return [],None
    endpoint=None
    for line in config.read_text().splitlines():
        if line.lstrip().startswith('['):break
        match=re.match(r'\s*openai_base_url\s*=\s*(.+)',line)
        if match:endpoint=ast.literal_eval(match.group(1))
    if not endpoint:return [],None
    values=['model_provider="batch_existing_http"','model_providers.batch_existing_http.name="OpenAI"','model_providers.batch_existing_http.base_url='+json.dumps(endpoint),'model_providers.batch_existing_http.wire_api="responses"','model_providers.batch_existing_http.requires_openai_auth=true','model_providers.batch_existing_http.supports_websockets=false']
    return [arg for value in values for arg in ('-c',value)],endpoint


def planning_json_exhaustion(job, directory, digest):
    """Recognize three consecutive malformed planning finals, including on resume."""
    if not job['key'].startswith('planning-'):
        return None
    statuses = sorted(directory.glob('attempt-*.status.json'),
                      key=lambda p: int(p.name.split('.')[0].split('-')[1]))[-3:]
    if len(statuses) != 3:
        return None
    numbers = [int(p.name.split('.')[0].split('-')[1]) for p in statuses]
    if numbers != list(range(numbers[0], numbers[0] + 3)):
        return None
    failures = []
    for path in statuses:
        status = json.loads(path.read_text())
        final = path.with_name(path.name.replace('.status.json', '.final.txt'))
        if status.get('state') != 'failed' or status.get('prompt_sha256') != digest or not final.is_file():
            return None
        try:
            parse_response(final.read_text())
        except json.JSONDecodeError as exc:
            # Do not classify transport failures with partial files as JSON failures.
            if status.get('error') != str(exc):
                return None
            failures.append({'attempt': path.stem.split('.')[0], 'file': str(final),
                             'line': exc.lineno, 'column': exc.colno,
                             'position': exc.pos, 'error': str(exc)})
        except (ValueError, OSError):
            return None
        else:
            return None
    return {'key': job['key'], 'engine': 'codex', 'prompt_sha256': digest,
            'error': failures[-1]['error'],
            'error_type': 'invalid_json_retry_exhausted',
            'failed_attempts': failures}


def run_codex_job(job, *, root, codex=None, timeout=900, retries=2, api_config=None):
    original_key = job['key']
    if api_config is not None:
        from execution.responses_worker import validate_config, api_job_key
        api_config = validate_config(api_config)
        job = {**job, 'key': api_job_key(job['key'], api_config),
               'engine': 'openai_api', '_api_config': api_config}
    # All callers, including old configs, share exactly three total failures.
    from execution.invalid_generation_policy import run_with_invalid_limit
    if job['key'].startswith('routing-'):
        job = {**job, '_validate_saved_record': lambda record: validate_routing(
            record, job.get('taxonomy'), job.get('requested_task_type'))}
    result = run_with_invalid_limit(job,
        lambda current: _run_codex_job(current, root=root, codex=codex, timeout=timeout, retries=0),
        root, 3)
    if api_config is not None:
        result = {**result, 'key': original_key, 'api_job_key': job['key']}
    return result


def _run_codex_job(job, *, root, codex, timeout=900, retries=2):
    """Immutable input-hashed cache; interrupted attempts are retried, never accepted."""
    prompt, key = job['prompt'], job['key']
    api_config = job.get('_api_config')
    engine = 'openai_api' if api_config is not None else 'codex'
    partition = job.get('_partition_response') or (partition_routing if key.startswith('routing-') else None)
    if STOPPING.is_set():return {'key':key,'engine':engine,'error':'interrupted_before_start'}
    digest = hashlib.sha256(prompt.encode()).hexdigest()
    directory = Path(root).resolve() / 'jobs' / key / digest[:16]
    directory.mkdir(parents=True, exist_ok=True)
    result_path = directory / 'result.json'
    if result_path.exists():
        cached=json.loads(result_path.read_text())
        if partition:
            records, errors, unexpected = partition(cached['response'], job)
            cached.update(response={'decisions': records}, record_errors=errors, unexpected_paths=unexpected)
        else:
            validate_job_response(cached['response'],job)
        if job.get('_response_check'):
            job['_response_check'](cached['response'])
        return cached
    exhausted = planning_json_exhaustion(job, directory, digest)
    if exhausted:
        return exhausted
    (directory / 'prompt.txt').write_text(prompt)
    prior = list(directory.glob('attempt-*.status.json'))
    start_attempt = max([int(p.name.split('.')[0].split('-')[1]) for p in prior] or [0])
    last_error = None
    invalid_response = False
    failure = {}
    for attempt in range(start_attempt + 1, start_attempt + retries + 2):
        response_received = False
        validating_response = False
        if STOPPING.is_set():return {'key':key,'engine':engine,'error':'interrupted_before_attempt'}
        prefix = directory / f'attempt-{attempt:03d}'
        final = prefix.with_suffix('.final.txt')
        started = time.time()
        overrides,endpoint=([], None) if api_config is not None else transport_overrides()
        command = [codex, 'exec', *overrides, '--ephemeral', '--skip-git-repo-check', '--sandbox', 'read-only', '--color', 'never', '--json', '--output-last-message', str(final), '-']
        status = {'started_at': started, 'prompt_sha256': digest, 'command': [arg.replace(endpoint,'<existing_endpoint>') if endpoint else arg for arg in command], 'transport': 'existing_endpoint_http' if overrides else 'inherited', 'engine': engine, 'model_selection': 'inherited_cli_configuration'}
        if api_config is not None:
            config_path = directory / 'api_config.json'
            atomic_json(config_path, api_config)
            command = [_layout_sys.executable, str(BASE / 'src/execution/responses_worker.py'),
                       '--config', str(config_path), '--output-last-message', str(final),
                       '--timeout', str(timeout)]
            status.update(command=command, transport='responses_api',
                          model_selection=api_config['model'], reasoning_effort=api_config['reasoning_effort'])
        atomic_json(prefix.with_suffix('.status.json'), {**status, 'state': 'running'})
        try:
            with prefix.with_suffix('.events.jsonl').open('w') as stdout, prefix.with_suffix('.stderr.log').open('w') as stderr:
                process = subprocess.Popen(
                    command, cwd=Path(job.get('cwd') or BASE), stdin=subprocess.PIPE,
                    stdout=stdout, stderr=stderr, text=True, start_new_session=True,
                )
                try:
                    with ACTIVE_LOCK: ACTIVE_PROCESSES.add(process)
                    process.stdin.write(prompt)
                    process.stdin.close()
                    transport_status = 'normal'
                    candidate = None
                    candidate_seen_at = None
                    deadline = time.monotonic() + timeout
                    while process.poll() is None:
                        if time.monotonic() > deadline: raise subprocess.TimeoutExpired(command, timeout)
                        for line in prefix.with_suffix('.events.jsonl').read_text().splitlines():
                            try:
                                event = json.loads(line)
                                item = event.get('item', {})
                                if event.get('type') != 'item.completed' or item.get('type') != 'agent_message': continue
                                value = parse_response(item['text'])
                                records = value.get(job['response_key'])
                                if not isinstance(records, list): continue
                                if any(not isinstance(r, dict) for r in records): continue
                                paths = [r.get('file_path' if job['response_key'] == 'decisions' else 'seed_file') for r in records]
                                if any(not isinstance(p, str) for p in paths): continue
                                if len(paths) != len(set(paths)) or set(paths) != set(job['expected_paths']): continue
                                candidate = item['text']
                                if candidate_seen_at is None: candidate_seen_at = time.monotonic()
                            except (ValueError, KeyError, TypeError): continue
                        # Give the CLI a short grace period to emit turn.completed
                        # usage. Some compatible endpoints omit the terminal event,
                        # so retain the proven early-completion fallback.
                        if candidate is not None and time.monotonic() - candidate_seen_at >= 5:
                            final.write_text(candidate)
                            transport_status = 'completed_message_without_turn_completion'
                            os.killpg(process.pid, signal.SIGTERM)
                            try: process.wait(timeout=10)
                            except subprocess.TimeoutExpired:
                                os.killpg(process.pid, signal.SIGKILL); process.wait()
                            break
                        time.sleep(0.25)
                except BaseException:
                    os.killpg(process.pid, signal.SIGTERM)
                    try: process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    raise
            with ACTIVE_LOCK: ACTIVE_PROCESSES.discard(process)
            if process.returncode and transport_status == 'normal':
                error_path = prefix.with_suffix('.error.json')
                detail = json.loads(error_path.read_text()).get('message', '') if error_path.exists() else ''
                raise RuntimeError(f'{"Responses API" if api_config is not None else "Codex"} exit status {process.returncode}: {detail}; inspect {prefix.name}.stderr.log')
            response_text = final.read_text()
            response_received = True
            validating_response = True
            value = parse_response(response_text)
            expected = job['response_key']
            if not isinstance(value.get(expected), list):
                raise ValueError(f'missing list: {expected}')
            record_errors, unexpected = {}, []
            if partition:
                records, record_errors, unexpected = partition(value, job)
                value = {'decisions': records}
            else:
                validate_job_response(value, job)
            if job.get('_response_check'):
                job['_response_check'](value)
            validating_response = False
            result = {'key': key, 'prompt_sha256': digest, 'engine': engine, 'response': value, 'completed_at': time.time(), 'attempt': attempt, 'transport_status': transport_status, 'response_file': str(final)}
            if api_config is not None:
                result.update(model=api_config['model'], reasoning_effort=api_config['reasoning_effort'])
            if partition:
                result.update(record_errors=record_errors, unexpected_paths=unexpected)
            atomic_json(result_path, result)
            atomic_json(prefix.with_suffix('.status.json'), {**status, 'state': 'complete', 'elapsed_seconds': time.time() - started})
            return result
        except Exception as exc:
            if 'process' in locals():
                with ACTIVE_LOCK: ACTIVE_PROCESSES.discard(process)
            last_error = str(exc)
            invalid_response = response_received and validating_response and isinstance(exc, (ValueError, KeyError, TypeError))
            failure = {'error': last_error, 'invalid_response': invalid_response,
                       'interrupted': STOPPING.is_set(),
                       'prompt_sha256': digest, 'response_file': str(final)}
            failure['error_details'] = response_error_details(exc) if invalid_response else {
                'kind': 'generation', 'exception_type': type(exc).__name__, 'message': last_error[:1000]}
            atomic_json(prefix.with_suffix('.status.json'), {**status, **failure, 'state': 'failed', 'elapsed_seconds': time.time() - started})
            exhausted = planning_json_exhaustion(job, directory, digest)
            if exhausted:
                return exhausted
            if invalid_response and job.get('_feedback_retry'):
                break
            if attempt < start_attempt + retries + 1:
                time.sleep(min(30, 3 * (attempt - start_attempt)))
    return {'key': key, 'engine': engine, **failure}


def execute_jobs(jobs, args):
    """Bound queued calls so concurrency changes and shutdown do not launch a backlog."""
    finished = failed = partial = 0
    pending = iter(jobs)
    exhausted = False
    active = {}
    with ThreadPoolExecutor(max_workers=64) as pool:
        while active or not exhausted:
            if STOPPING.is_set():
                for future in active: future.cancel()
                break
            control_path = getattr(args, 'control_file', None)
            control = json.loads(control_path.read_text()) if control_path and control_path.exists() else {}
            workers = int(control.get('routing_workers' if args.stage == 'routing' else 'planning_workers', args.workers))
            if not 1 <= workers <= 64: raise ValueError('controlled workers must be 1..64')
            stop = control.get('stop_routing', False) if args.stage == 'routing' else control.get('stop_after_wave', False)
            pause = control.get('pause_routing', False) if args.stage == 'routing' else control.get('pause_after_wave', False)
            if stop:
                exhausted = True
            while not exhausted and not pause and len(active) < workers:
                try: job = next(pending)
                except StopIteration:
                    exhausted = True
                    break
                future = pool.submit(run_codex_job, job, root=args.output, codex=args.codex, timeout=args.timeout, retries=args.retries, **({'api_config': args.api_config} if getattr(args, 'api_config', None) is not None else {}))
                active[future] = job
            if not active:
                if pause and not exhausted:
                    time.sleep(1)
                    continue
                break
            done, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                active.pop(future)
                result = future.result()
                finished += 1
                failed += int('error' in result)
                partial += int(bool(result.get('record_errors')))
                atomic_json(args.output / f'{args.stage}.progress.json', {'stage': args.stage, 'finished_jobs': finished, 'total_jobs': len(jobs), 'failed_jobs': failed, 'partial_jobs': partial, 'active_jobs': len(active), 'worker_limit': workers, 'stopped_early': bool(stop), 'updated_at': time.time()})
                print(json.dumps({'job': result['key'], 'state': 'failed' if 'error' in result else ('partial' if result.get('record_errors') else 'complete'), 'done': finished, 'total': len(jobs)}), flush=True)
                yield result


def main():
    signal.signal(signal.SIGTERM, terminate_active)
    signal.signal(signal.SIGINT, terminate_active)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', choices=['routing', 'planning'], required=True)
    parser.add_argument('--input', type=Path, required=True)
    parser.add_argument('--inventory', type=Path)
    parser.add_argument('--source-root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--kind', choices=KINDS)
    parser.add_argument('--workers', type=int, default=3)
    parser.add_argument('--control-file', type=Path)
    parser.add_argument('--batch-size', type=int)
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--timeout', type=int, default=1200)
    parser.add_argument('--retries', type=int, default=2)
    parser.add_argument('--codex', default='codex')
    args = parser.parse_args()
    if args.workers < 1: parser.error('--workers must be positive')
    if args.offset < 0 or args.limit < 0: parser.error('offset/limit must be nonnegative')
    rows = load_rows(args.input)
    if args.stage == 'planning':
        if not all([args.kind, args.inventory, args.source_root]): parser.error('planning requires --kind --inventory --source-root')
    elif args.source_root is None:
        parser.error('routing requires --source-root for source-backed routing')
        rows = [r for r in rows if r.get('is_suitable') and r.get('selected_for_task') == args.kind]
    rows = rows[args.offset:args.offset + args.limit if args.limit else None]
    size = args.batch_size or (80 if args.stage == 'routing' else 6)
    if size < 1: parser.error('--batch-size must be positive')
    from batch_plan_packets import build_routing_prompt, build_planning_prompt, planning_packets, MaterialIndex
    inventory = load_rows(args.inventory) if args.inventory else []
    index = MaterialIndex(inventory) if args.kind == 'feature_implementation' else None
    jobs, metadata = [], {}
    for start in range(0, len(rows), size):
        batch = rows[start:start + size]
        paths = [r['file_path'] for r in batch]
        key = f'{args.stage}-{args.kind or "all"}-' + hashlib.sha256('\n'.join(paths).encode()).hexdigest()[:16]
        if args.stage == 'routing':
            prompt, response_key = build_routing_prompt(batch, args.source_root), 'decisions'
        else:
            packets = planning_packets(args.kind, batch, inventory, args.source_root, material_index=index)
            prompt = build_planning_prompt(args.kind, batch, inventory, args.source_root, packets=packets)
            metadata.update({p['seed_file']: p for p in packets})
            response_key = 'plans'
        jobs.append({'key': key, 'prompt': prompt, 'response_key': response_key, 'expected_paths': paths})
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    sources = {r['file_path']: r for r in rows}
    output = []
    destination = args.output / ('routing.jsonl' if args.stage == 'routing' else f'{args.kind}.raw_plans.jsonl')
    merged = {r.get('file_path', r.get('seed_file')): r for r in load_rows(destination)} if destination.exists() else {}
    for result in execute_jobs(jobs, args):
        results.append(result)
        if 'error' in result and not result.get('discarded_invalid'): continue
        if result.get('discarded_invalid'):
            # Persistent task policy is the terminal rejection; keep any valid routing peers.
            atomic_json(args.output/(args.stage+'.discarded.json'),
                        [r for r in results if r.get('discarded_invalid')])
            if not result.get('response'): continue
        for response in result['response']['decisions' if args.stage == 'routing' else 'plans']:
            path = response.get('file_path', response.get('seed_file'))
            source = sources[path]
            if args.stage == 'routing':
                row = {**source, **response, 'review_status': 'codex_reviewed'}
            else:
                row = {**response, 'seed_file': path, 'task_type': args.kind, 'source_sha256': source['source_sha256'], 'seed_id': source['seed_id'], 'source_index': source.get('source_index'), 'cluster_id': source.get('cluster_id'), 'cluster_name': source.get('cluster_name')}
                row['software'] = 'slang'
                row['planner'] = 'Codex'
                row['task_id'] = 'slang_' + args.kind + '_' + str(source['source_index']).zfill(5)
                if args.kind != 'feature_implementation':
                    row['source_evidence_windows'] = [{k: seg[k] for k in ('line_start','line_end')} for seg in metadata[path]['seed']['source_excerpt']['segments']]
                if args.kind == 'feature_implementation':
                    row['retrieval_materials'] = [{k: v for k, v in m.items() if k != 'source_excerpt'} for m in metadata[path]['materials']]
            row['codex_provenance'] = result.get('record_provenance', {}).get(path) or {k: result[k] for k in ('engine', 'key', 'prompt_sha256', 'completed_at', 'attempt', 'transport_status')}
            output.append(row)
            merged[path] = row
        write_rows(destination, merged.values())
    output.sort(key=lambda r: r.get('source_index') if isinstance(r.get('source_index'), int) else 10**12)
    destination = args.output / ('routing.jsonl' if args.stage == 'routing' else f'{args.kind}.raw_plans.jsonl')
    # Merge by source identity so a later pilot/batch cannot erase earlier work.
    merged = {r.get('file_path', r.get('seed_file')): r for r in load_rows(destination)} if destination.exists() else {}
    merged.update({r.get('file_path', r.get('seed_file')): r for r in output})
    write_rows(destination, merged.values())
    print(json.dumps({'output': str(destination), 'records': len(merged), 'failed_jobs': sum('error' in r for r in results)}), flush=True)
    if any(('error' in r or r.get('record_errors')) and not r.get('discarded_invalid') for r in results): raise SystemExit(2)


if __name__ == '__main__': main()
