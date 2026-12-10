#!/usr/bin/env python3
"""Run resumable task routing and planning, with optional per-kind quotas."""
from __future__ import annotations
import os
# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import copy
from types import SimpleNamespace
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
import hashlib
import json
from pathlib import Path
import time
import signal
from run_codex_batch_plans import KINDS, BASE, load_rows, write_rows, atomic_json, run_codex_job, terminate_active, validate_review, validate_job_response, execute_jobs, partition_routing, parse_response
from batch_plan_packets import build_routing_prompt, planning_packets, build_planning_prompt, MaterialIndex, SOURCE_CACHE, build_review_prompt
from validate_batch_plans import validate_plan, export_plan
from batch_source_cache import ensure_cached, SourceUnavailable
from software_context import SOFTWARE_CONTEXTS


def recover_routing_outputs(output, candidates, routing, job_builder, api_config=None):
    """Recover immutable final responses only when the complete prompt still matches."""
    sources={row['file_path']:row for row in candidates}
    recovered=[]
    for prompt_path in sorted((output/'jobs').glob('routing-*/*/prompt.txt')):
        prompt=prompt_path.read_text()
        try:
            inputs=json.loads(prompt.rsplit('\nCANDIDATES:\n',1)[1])
            paths=[row['file_path'] for row in inputs]
            if not any(path not in routing for path in paths): continue
            job,_=job_builder('routing',None,[sources[path] for path in paths])
            if job['prompt'] != prompt: continue
            if api_config is not None:
                from execution.responses_worker import api_job_key
                if prompt_path.parent.parent.name != api_job_key(job['key'], api_config): continue
            elif '-api-' in prompt_path.parent.parent.name:
                continue
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        digest=hashlib.sha256(prompt.encode()).hexdigest()
        for final in sorted(prompt_path.parent.glob('attempt-*.final.txt'), reverse=True):
            status_path=final.with_name(final.name.replace('.final.txt','.status.json'))
            if not status_path.exists(): continue
            status=json.loads(status_path.read_text())
            if status.get('prompt_sha256') != digest: continue
            if status.get('state') not in ('complete','failed'): continue
            error=status.get('error','')
            if status['state']=='failed' and ('Responses API exit' in error or 'Codex exit' in error or 'timed out' in error or 'interrupted' in error): continue
            try:
                records,errors,unexpected=partition_routing(parse_response(final.read_text()),job)
            except (ValueError,TypeError,KeyError):
                continue
            for decision in records:
                path=decision['file_path']
                if path in routing: continue
                provenance={'key':prompt_path.parent.parent.name,'engine':status.get('engine','codex'),'prompt_sha256':digest,
                            'completed_at':status.get('started_at',0)+status.get('elapsed_seconds',0),
                            'transport_status':'recovered_saved_final','recovered_from':str(final)}
                routing[path]={**sources[path],**decision,'review_status':'codex_reviewed','codex_provenance':provenance}
                recovered.append({'file_path':path,'recovered_from':str(final)})
            write_rows(output/'routing.jsonl',routing.values())
    atomic_json(output/('routing.recovery-'+str(time.time_ns())+'.json'),{'recovered_count':len(recovered),'records':recovered})
    return len(recovered)


def balanced(rows, source_budget=48000):
    groups = defaultdict(deque)
    for row in sorted(rows, key=lambda r: (int(r.get('source_bytes') or 0)>source_budget, -float(r.get('task_selection_score', 0)))):
        groups[row.get('cluster_id', 'unassigned')].append(row)
    output = []
    while any(groups.values()):
        for key in sorted(groups):
            if groups[key]: output.append(groups[key].popleft())
    return output


def balance_routing_assignments(rows, current_counts, targets, *, excluded_paths=(), excluded_hashes=(), rejected_paths=(), blocked_task_types=None):
    """Assign each unique source only within the task types approved by Codex."""
    excluded_paths = set(excluded_paths)
    rejected_paths = set(rejected_paths)
    blocked_task_types = blocked_task_types or {}
    seen_hashes = set(excluded_hashes)
    assigned = Counter()
    desired = ({kind: max(0, targets[kind] - current_counts.get(kind, 0)) for kind in KINDS}
               if targets is not None else None)
    candidates = []
    for row in rows:
        if row['file_path'] in excluded_paths or row.get('is_suitable') is not True:
            continue
        row.pop('quota_assignment_excluded', None)
        if row['file_path'] in rejected_paths:
            row['quota_assignment_excluded'] = 'rejected_source'
            continue
        options = tuple(dict.fromkeys(row.get('suitable_task_types') or [row.get('selected_for_task')]))
        blocked = set(blocked_task_types.get(row['file_path'], ()))
        options = tuple(kind for kind in options if kind in KINDS and kind not in blocked)
        if not options:
            row['quota_assignment_excluded'] = 'no_unfailed_approved_type'
            continue
        options = tuple(kind for kind in options if desired is None or desired[kind] > 0)
        if not options:
            row['quota_assignment_excluded'] = 'no_remaining_approved_quota'
            continue
        candidates.append((len(options), -float(row.get('task_selection_score', 0)), row['file_path'], row, options))
    for _, _, _, row, options in sorted(candidates):
        source_hash = row.get('source_sha256')
        if source_hash and source_hash in seen_hashes:
            row['quota_assignment_excluded'] = 'duplicate_source_sha256'
            continue
        original = row.get('routing_model_selected_for_task', row.get('selected_for_task'))
        row.setdefault('routing_model_selected_for_task', original)
        chosen = min(
            options,
            key=lambda kind: (
                (assigned[kind] / desired[kind] if desired is not None
                 else current_counts.get(kind, 0) + assigned[kind]),
                0 if kind == original else 1,
                KINDS.index(kind),
            ),
        )
        row['selected_for_task'] = chosen
        row['quota_assignment'] = ('codex_suitable_types_global_balance_v1' if desired is not None
                                   else 'approved_types_available_balance_v1')
        assigned[chosen] += 1
        if source_hash:
            seen_hashes.add(source_hash)
    return assigned


def failed_task_types(records):
    """Collect prior rejected types without treating unrelated diagnostics as task types."""
    result = defaultdict(set)
    for record in records:
        path = record.get('seed_file')
        kind = record.get('task_type')
        if isinstance(path, str) and kind in KINDS:
            result[path].add(kind)
    return result


def discard_model_derived_source_fields(plan):
    """Let the validator reconstruct exact excerpts and hashes from line ranges."""
    if plan.get('task_type') == 'feature_implementation':
        return
    ground_truth = plan.get('ground_truth')
    if not isinstance(ground_truth, dict):
        return
    for key in ('correct_code_excerpt', 'correct_code_sha256', 'buggy_source_sha256'):
        ground_truth.pop(key, None)
    for mutation in ground_truth.get('mutations', []):
        if not isinstance(mutation, dict):
            continue
        mutation.pop('correct_code_excerpt', None)
        mutation.pop('correct_code_sha256', None)
        mutation.pop('buggy_code_sha256', None)
        if isinstance(mutation.get('old'), str) and isinstance(mutation.get('new'), str):
            mutation.pop('buggy_code_excerpt', None)



def recover_generated_plans(output, candidates, accepted, software):
    """Recover generated content; do not apply Plan quality or source-content gates."""
    if __import__('source_first_v4').enabled():
        # Reprocess checked job caches through the normal dependency gate on resume.
        # Raw accepted-shaped responses may have been deferred or not persisted yet.
        return []
    sources={r['file_path']:r for r in candidates}
    recovered=[]
    records=[]
    for ledger in [*sorted((output/'rejection_history').glob('*.jsonl')),output/'rejected.jsonl']:
        if ledger.exists():
            records.extend(r['raw_plan'] for r in load_rows(ledger) if isinstance(r.get('raw_plan'),dict))
    for path in sorted((output/'jobs').glob('planning-*/*/result.json')):
        result=json.loads(path.read_text())
        for raw in result.get('response',{}).get('plans',[]):
            plan=copy.deepcopy(raw)
            plan.setdefault('codex_provenance',{k:result.get(k) for k in ('key','engine','prompt_sha256','completed_at','transport_status')})
            # The job key records the authoring task kind even when the model omits it.
            if not plan.get('task_type'):
                plan['task_type']=next((k for k in KINDS if path.parent.parent.name.startswith('planning-'+k+'-')),None)
            records.append(plan)
    for ledger in sorted((output.parent/'history').glob('*/planning/accepted.jsonl')):
        records.extend(load_rows(ledger))
    for original in records:
        current=accepted.get(original.get('seed_file'))
        if current is None:continue
        old_hash=original.get('codex_provenance',{}).get('prompt_sha256')
        if old_hash and old_hash==current.get('codex_provenance',{}).get('prompt_sha256'):
            for field in ('scaffold_contract','source_evidence_windows','retrieval_materials'):
                if field not in current and field in original:current[field]=copy.deepcopy(original[field])
    archive=output/'generated.before-validation.jsonl'
    if not archive.exists():write_rows(archive,records)
    for plan in records:
        path=plan.get('seed_file');kind=plan.get('task_type')
        if path not in sources or path in accepted or kind not in KINDS or plan.get('is_suitable') is False:continue
        source=sources[path]
        plan=unvalidated_plan(plan)
        plan.update(task_id=software+'_'+kind+'_'+str(source['source_index']).zfill(5),
                    software=software,planner='Codex',seed_id=source['seed_id'],source_sha256=source['source_sha256'])
        accepted[path]=plan;recovered.append(path)
    atomic_json(output/('generation.recovery-'+str(time.time_ns())+'.json'),{'recovered':len(recovered),'files':recovered,'validation':'not_run'})
    return recovered


def unvalidated_plan(plan):
    """Keep model content for downstream processing without claiming validation."""
    plan=copy.deepcopy(plan)
    if plan.get('plan_version') in ('bench_coding_plan_v3_20261008', 'source_first_bench_inspired_v4'):
        plan['review_status'] = 'not_run'
        return plan
    for key in ('verification','semantic_review'):
        plan.pop(key,None)
    if isinstance(plan.get('ground_truth'),dict):
        plan['ground_truth'].pop('verification_oracle',None)
    plan['validation_status']='source_and_task_constraints_checked; behavioral_and_semantic_validation_not_run' if plan.get('validation',{}).get('structural_checks')=='passed' else 'not_run; deferred_to_downstream'
    plan['review_status']='not_run'
    return plan


def process_planning_batch(item, run, *, source_cache=SOURCE_CACHE, software='slang',
                           semantic_review=True, generation_only=False, validate=validate_plan,
                           review_prompt_builder=build_review_prompt):
    """One worker owns author/validation/review; shared datasets remain main-thread-owned."""
    kind,batch,job,packets=item
    sources={r['file_path']:r for r in batch};packet_map={r['seed_file']:r for r in packets}
    def prepare_plan(plan):
        path=plan['seed_file'];source=sources[path]
        plan.update(task_type=kind,source_sha256=source['source_sha256'],seed_id=source['seed_id'],cluster_id=source.get('cluster_id'),cluster_name=source.get('cluster_name'))
        plan['task_id']=software+'_'+kind+'_'+str(source['source_index']).zfill(5)
        plan['software']=software
        # Keep the original source location for downstream QA/CoT traceability.
        profile_path=os.environ.get('WORKFLOW_SOFTWARE_PROFILE_PATH')
        if profile_path and Path(profile_path).is_file():
            try:
                profile=json.loads(Path(profile_path).read_text())
                source_root=profile.get('source_root')
                if isinstance(source_root,str):
                    plan['source_root']=source_root
                    plan['source_relative_path']=path
                    plan['source_file_path']=str((Path(source_root)/path).resolve())
            except (OSError,ValueError,TypeError):
                pass
        plan['planner']='Codex'
        packet=packet_map[path]
        if __import__('source_first_v4').enabled():
            plan['plan_version'] = 'source_first_bench_inspired_v4'
        plan['supporting_sources']=[{k:v for k,v in material.items() if k!='source_excerpt'} for material in packet.get('supporting_sources',[])]
        plan['unresolved_direct_dependencies']=packet.get('unresolved_direct_dependencies',[])
        requirements=plan.get('execution_requirements',{})
        if not isinstance(requirements,dict):requirements={'model_requirements':requirements}
        requirements.update(
            supporting_source_files=[m['file_path'] for m in plan['supporting_sources']],
            unresolved_direct_dependencies=plan['unresolved_direct_dependencies'],
            toolchain_status='not_prepared',
            build_validation='not_run',
        )
        plan['execution_requirements']=requirements
        if kind!='feature_implementation':plan['source_evidence_windows']=[{k:seg[k] for k in ('line_start','line_end')} for seg in packet_map[path]['seed']['source_excerpt']['segments']]
        if kind=='feature_implementation':plan['retrieval_materials']=[{k:v for k,v in m.items() if k!='source_excerpt'} for m in packet_map[path]['materials']]
        discard_model_derived_source_fields(plan)
        return plan

    def response_check(value):
        for raw in value['plans']:
            from source_first_v4 import enabled as v4_enabled, check_metadata, pending_draft
            if v4_enabled():
                check_metadata(raw, packet_map[raw['seed_file']])
                if pending_draft(raw):
                    continue
            from bench_v3_adapter import enabled, validate_alignment
            if enabled(software, kind):
                validate_alignment(raw, packet_map[raw['seed_file']], kind)
            if type(raw.get('is_suitable')) is not bool:
                raise ValueError('Plan is_suitable must be boolean: ' + raw['seed_file'])
            if not raw['is_suitable']:
                continue
            plan = prepare_plan(copy.deepcopy(raw))
            try:
                if generation_only:
                    validate(plan, source_cache, require_verification=False)
                else:
                    validate(plan, source_cache)
            except (ValueError, KeyError, TypeError, SyntaxError) as exc:
                raise ValueError('Plan validation failed for ' + raw['seed_file'] + ': ' + str(exc)) from exc

    job = {**job, '_response_check': response_check}
    result=run(job)
    if result.get('discarded_invalid'):
        return {'accepted':[], 'rejected':{r['file_path']:{
            'seed_file':r['file_path'],'task_type':kind,'state':'invalid_generation_discarded',
            'reason':result['error'],'invalid_count':result['invalid_count'],
            'policy_log':result['policy_log']} for r in batch}}
    if result.get('error_type') == 'invalid_json_retry_exhausted':
        # Persist a terminal decision for each seed so resumes also skip this batch.
        rejected = {row['file_path']: {
            'seed_file': row['file_path'], 'task_type': kind,
            'state': 'invalid_json_retry_exhausted',
            'reason': 'Discarded after three consecutive invalid JSON responses: ' + result['error'],
            'failed_attempts': result['failed_attempts'],
            'codex_provenance': {key: result[key] for key in ('key', 'engine', 'prompt_sha256')},
        } for row in batch}
        return {'accepted': [], 'rejected': rejected}
    if 'error' in result:return {'accepted':[], 'rejected':{}, 'error':result['error'], 'stage':'author'}
    validate_job_response(result['response'],job)
    result=copy.deepcopy(result)
    rejected={}
    approved=[]
    sources={r['file_path']:r for r in batch};packet_map={r['seed_file']:r for r in packets}
    pending_review=[]
    deferred=[]
    for plan in result['response']['plans']:
        path = plan['seed_file']
        plan = prepare_plan(plan)
        plan['codex_provenance']={k:result[k] for k in ('key','engine','prompt_sha256','completed_at','transport_status')}
        from source_first_v4 import enabled as v4_enabled, pending_draft, dependency_hold
        if v4_enabled() and pending_draft(plan):
            plan.update(state='pending_dependencies', release_gate='blocked_dependencies', verification_status='not_run')
            deferred.append(plan)
            continue
        try:
            if plan.get('is_suitable') is not True:raise ValueError(plan.get('unsuitable_reason','Codex rejected source'))
            normalized=validate(plan,source_cache,require_verification=False) if generation_only else validate(plan,source_cache)
            if generation_only:normalized=unvalidated_plan(normalized)
            if normalized.get('is_suitable') is not True:raise ValueError(normalized.get('unsuitable_reason','Codex rejected source'))
            if v4_enabled() and dependency_hold(normalized,packet_map[path]):
                normalized.update(state='pending_dependencies', planning_status='pending_dependencies', release_gate='blocked_dependencies', verification_status='not_run')
                deferred.append(normalized)
            else:
                pending_review.append(normalized)
        except (ValueError,OSError,KeyError,TypeError,SyntaxError) as exc:
            rejected[path]={'seed_file':path,'task_type':kind,'reason':str(exc),'raw_plan':plan,'codex_provenance':plan['codex_provenance']}
    if pending_review and (generation_only or not semantic_review):
        for normalized in pending_review:
            normalized.setdefault('validation', {})['semantic_validation'] = 'not_run'
            normalized['validation_status'] = 'source_and_structure_checked; behavioral_and_semantic_validation_not_run'
            approved.append(normalized)
    elif pending_review:
        review_packets=[packet_map[p['seed_file']] for p in pending_review]
        review_job={'key':'review-'+job['key'],'prompt':review_prompt_builder(pending_review,review_packets),'response_key':'decisions','expected_paths':[p['seed_file'] for p in pending_review], 'cwd':job.get('cwd')}
        review_result=run(review_job)
        if review_result.get('discarded_invalid'):
            for plan in pending_review:
                path = plan['seed_file']
                rejected[path] = {'seed_file': path, 'task_type': kind,
                    'state': 'invalid_generation_discarded', 'stage': 'semantic_review',
                    'reason': review_result['error'], 'invalid_count': review_result['invalid_count'],
                    'policy_log': review_result['policy_log']}
            return {'accepted': [], 'rejected': rejected, 'pending_dependencies': deferred}
        if 'error' in review_result:return {'accepted':[], 'rejected':rejected, 'pending_dependencies':deferred, 'error':review_result['error'], 'stage':'semantic_review'}
        validate_job_response(review_result['response'],review_job)
        decisions={d['file_path']:d for d in review_result['response']['decisions']}
        provenance={k:review_result[k] for k in ('key','engine','prompt_sha256','completed_at','transport_status')}
        for normalized in pending_review:
            path=normalized['seed_file'];decision=decisions[path]
            normalized['semantic_review']={**decision,'codex_provenance':provenance,'source':'independent_codex_exec'}
            if decision['approved'] is not True:
                rejected[path]={'seed_file':path,'task_type':kind,'state':'semantic_rejected','reason':decision['issues'],'raw_plan':normalized}
                continue
            normalized.setdefault('validation',{})['semantic_validation']='codex_reviewed_not_executed'
            approved.append(normalized)
    return {'accepted':approved,'rejected':rejected,'pending_dependencies':deferred}



def prepare_and_process_batch(kind, batch, snapshot, run, *, source_root,
                              source_cache=SOURCE_CACHE, software='slang',
                              dependency_inventory=None, max_source_chars=48000,
                              semantic_review=True, retry_tag='', generation_only=False):
    """Worker captures immutable routing/material snapshots and never writes shared datasets."""
    classified,index=snapshot
    valid=[];packets=[];rejected={}
    with ThreadPoolExecutor(max_workers=min(4,len(batch))) as preparation:
        futures=[(row,preparation.submit(
            planning_packets, kind, [row], classified, source_root, max_source_chars,
            index if kind=='feature_implementation' else None,
            source_cache=source_cache, dependency_inventory=dependency_inventory,
            software=software,
        )) for row in batch]
        for row,future in futures:
            try:packets.extend(future.result());valid.append(row)
            except (SourceUnavailable,OSError,ValueError) as exc:
                rejected[row['file_path']]={'seed_file':row['file_path'],'task_type':kind,'reason':str(exc),'state':'source_unavailable'}
    if not valid:return {'accepted':[],'rejected':rejected}
    key='planning-'+kind+'-'+hashlib.sha256('\n'.join(row['file_path'] for row in valid).encode()).hexdigest()[:16]
    if retry_tag:key+='-'+hashlib.sha256(retry_tag.encode()).hexdigest()[:8]
    job={'key':key,'prompt':build_planning_prompt(
        kind, valid, classified, source_root, packets=packets, software=software,
        source_cache=source_cache, dependency_inventory=dependency_inventory,
    ),'response_key':'plans','expected_paths':[row['file_path'] for row in valid],
         'cwd':str(Path(source_root).resolve())}
    from bench_v3_adapter import enabled
    if generation_only and not enabled(software, kind) and not __import__('source_first_v4').enabled():
        job['prompt'] += '\n本次仅生成Plan，审核、验证及可执行题目构建由下游处理。本条覆盖前文对应字段要求：不要输出verification、verification_oracle或验收结果，不执行独立模型审核或运行测试。必须满足源码定位、题型约束及适用性要求；模块题仍须scaffold_contract说明保留接口及删除主体范围。不适合出题时明确拒绝。不声称行为验证已通过。\n'
    result=process_planning_batch(
        (kind,valid,job,packets), run, source_cache=source_cache, software=software,
        semantic_review=semantic_review, generation_only=generation_only,
    )
    result['rejected'].update(rejected)
    result['key']=key
    return result


def dynamic_planning_scheduler(*, refresh, process, persist, counts, control, report,
                               target, workers=4, batch_size=3, feature_batch_size=1,
                               follow=False, poll_seconds=1.0):
    """Bounded submission; only this thread persists outputs and owns quota reservations."""
    targets = ({kind: target for kind in KINDS} if isinstance(target, int)
               else {kind: target[kind] for kind in KINDS})
    attempted=set();inflight=set();reserved=Counter();futures={};failed=False
    with ThreadPoolExecutor(max_workers=128) as pool:
        while True:
            config=control()
            limit=config.get('planning_workers',workers)
            if not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=128:raise ValueError('planning_workers must be integer 1..128')
            for flag in ('pause_after_wave','stop_after_wave'):
                if flag in config and not isinstance(config[flag],bool):raise ValueError(flag+' must be boolean')
            paused=config.get('pause_after_wave',False);stopping=config.get('stop_after_wave',False)
            snapshot=refresh()
            queues={kind:deque(row for row in snapshot['queues'][kind] if row['file_path'] not in attempted and row['file_path'] not in inflight) for kind in KINDS}
            if not paused and not stopping and not failed:
                while len(futures)<limit:
                    tally=counts()
                    available=[kind for kind in KINDS if queues[kind] and tally[kind]+reserved[kind]<targets[kind]]
                    if not available:break
                    kind=min(available,key=lambda k:tally[k]+reserved[k])
                    size=feature_batch_size if kind=='feature_implementation' else batch_size
                    number=min(size,targets[kind]-tally[kind]-reserved[kind],len(queues[kind]))
                    batch=[queues[kind].popleft() for _ in range(number)]
                    paths={row['file_path'] for row in batch}
                    if len(paths)!=len(batch) or paths & inflight:raise ValueError('duplicate scheduled seed')
                    attempted.update(paths);inflight.update(paths);reserved[kind]+=number
                    future=pool.submit(process,kind,batch,snapshot['snapshot'])
                    futures[future]=(kind,paths,number)
            if not futures:
                if failed:return 'planning_failed'
                if all(counts()[kind]>=targets[kind] for kind in KINDS):return 'complete'
                if stopping:return 'stopped_after_wave'
                if paused:
                    report('paused_after_wave');time.sleep(poll_seconds);continue
                if follow and not snapshot['fully_routed']:
                    report('awaiting_more_routing');time.sleep(min(20,poll_seconds));continue
                return 'insufficient_candidates' if snapshot['fully_routed'] else 'awaiting_more_routing'
            report('planning_draining' if paused or stopping or failed else 'planning')
            done,_=wait(futures,timeout=poll_seconds,return_when=FIRST_COMPLETED)
            for future in done:
                kind,paths,number=futures.pop(future)
                try:outcome=future.result()
                except Exception as exc:outcome={'accepted':[],'rejected':{},'error':str(exc),'stage':'worker'}
                persist(kind,outcome)
                reserved[kind]-=number;inflight.difference_update(paths)
                if 'error' in outcome:failed=True
                if counts()[kind]>targets[kind]:raise ValueError('accepted quota exceeded')


def main():
    signal.signal(signal.SIGTERM, terminate_active)
    signal.signal(signal.SIGINT, terminate_active)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--all-candidates', action='store_true', help='Process all available seeds using model-selected task types, without target quotas')
    p.add_argument('--generation-only', action='store_true', help='Save model Plans without review, validation or executable dataset construction')
    p.add_argument('--candidates', type=Path, required=True)
    p.add_argument('--inventory', type=Path, required=True)
    p.add_argument('--source-root', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--software', choices=sorted(SOFTWARE_CONTEXTS), default='slang')
    p.add_argument('--taxonomy', type=Path, default=BASE / 'work/slang/sample10/decisions/taxonomy.json')
    p.add_argument('--source-cache', type=Path)
    p.add_argument('--existing', type=Path)
    p.add_argument('--follow-routing', action='store_true')
    p.add_argument('--control-file', type=Path, help='Runtime worker controls; defaults to OUTPUT/control.json')
    p.add_argument('--retry-rejected', action='store_true', help='Archive prior rejection records and give each rejected seed one fresh attempt this run')
    p.add_argument('--retry-tag', default='', help='Stable cache-bypass tag for a retry run; reuse the same value when resuming it')
    p.add_argument('--skip-routing', action='store_true', help='Plan only already-reviewed routing rows; mark awaiting_more_routing if short')
    p.add_argument('--routing-only', action='store_true', help='Complete routing without starting planning')
    p.add_argument('--reroute-candidates', action='store_true', help='Re-review supplied candidates even when routing.jsonl already contains them')
    p.add_argument('--routing-target-kind', choices=KINDS, help='Require routing to assess only this task type without relaxing suitability checks')
    p.add_argument('--balance-routing', action='store_true', help='Globally balance routing only among each seed\'s Codex-approved suitable task types')
    p.add_argument('--skip-semantic-review', action='store_true', help='Stop after deterministic source and structural validation; do not run the second Codex review pass')
    p.add_argument('--additional-accepted', type=Path, action='append', default=[])
    p.add_argument('--target-per-kind', type=int, default=1250)
    p.add_argument('--target-counts', type=Path,
                   help='JSON object with an exact cumulative target for each task type')
    p.add_argument('--workers', type=int, default=2)
    p.add_argument('--routing-batch-size', type=int, default=80)
    p.add_argument('--routing-source-chars', type=int, default=48000)
    p.add_argument('--planning-batch-size', type=int, default=3)
    p.add_argument('--feature-batch-size', type=int, default=1)
    p.add_argument('--planning-source-chars', type=int, default=48000)
    p.add_argument('--timeout', type=int, default=1200)
    p.add_argument('--retries', type=int, default=2)
    p.add_argument('--codex', default='codex')
    p.add_argument('--api-config', type=Path, help='Responses API configuration (no literal secrets)')
    args = p.parse_args()
    if args.api_config is not None:
        from execution.responses_worker import validate_config
        args.api_config = validate_config(json.loads(args.api_config.read_text()))
    if args.control_file is None:
        args.control_file = args.output / 'control.json'
    if args.all_candidates and (args.balance_routing or args.target_counts or args.follow_routing): p.error('--all-candidates conflicts with quota balancing, explicit targets, or follow-routing')
    if args.routing_only and args.skip_routing:p.error('--routing-only conflicts with --skip-routing')
    if args.retry_tag and not args.retry_rejected:p.error('--retry-tag requires --retry-rejected')
    if min(args.workers,args.target_per_kind,args.routing_batch_size,args.routing_source_chars,
           args.planning_batch_size,args.feature_batch_size,args.planning_source_chars) < 1:
        p.error('counts must be positive')
    args.output.mkdir(parents=True, exist_ok=True)
    source_cache = args.source_cache or (SOURCE_CACHE if args.software == 'slang' else args.output / 'source_cache')
    existing_dir = args.existing or (BASE / 'plans/slang/sample10/private' if args.software == 'slang' else None)
    taxonomy = json.loads(args.taxonomy.read_text())
    if not isinstance(taxonomy, list) or not taxonomy:
        p.error('--taxonomy must be a nonempty JSON array')
    candidates = load_rows(args.candidates)
    inventory = load_rows(args.inventory)
    existing = [json.loads(f.read_text()) for f in sorted(existing_dir.glob('*.json'))] if existing_dir else []
    targets = ({kind: args.target_per_kind for kind in KINDS} if args.target_counts is None
               else json.loads(args.target_counts.read_text()))
    if set(targets) != set(KINDS) or any(type(targets[k]) is not int or targets[k] < 1 for k in KINDS):
        p.error('--target-counts must contain one positive integer for every task type')
    if args.all_candidates: targets = {kind: len(candidates) + len(existing) for kind in KINDS}
    existing_paths = {r['seed_file'] for r in existing}
    accepted_path = args.output / 'accepted.jsonl'
    resumed_rows=load_rows(accepted_path) if accepted_path.exists() else []
    accepted = {r['seed_file']:r for r in resumed_rows}
    if len(accepted)!=len(resumed_rows):raise ValueError('duplicate resumed seed')
    if args.generation_only:
        recovered=recover_generated_plans(args.output,candidates,accepted,args.software)
        print(json.dumps({'stage':'generation_recovery','recovered':len(recovered),'plans':len(accepted)}),flush=True)
    for imported_path in args.additional_accepted:
        for imported in load_rows(imported_path):
            if imported['seed_file'] in accepted:accepted[imported['seed_file']]=imported
    constraint_rejections={}
    for path,plan in list(accepted.items()):
        if args.generation_only:
            try:
                discard_model_derived_source_fields(plan)
                accepted[path]=unvalidated_plan(validate_plan(plan,source_cache,require_verification=False))
            except (ValueError,OSError,KeyError,TypeError,SyntaxError) as exc:
                constraint_rejections[path]={'seed_file':path,'task_type':plan.get('task_type'),'state':'constraint_rejected','reason':str(exc),'raw_plan':plan}
                del accepted[path]
            continue
        if path in existing_paths:raise ValueError('resumed accepted overlaps existing seed')
        review=plan.get('semantic_review')
        if review is not None:
            validate_review(review)
            if review.get('approved') is not True or not review.get('source'):raise ValueError('resumed accepted has invalid independent review')
        elif not args.skip_semantic_review:
            raise ValueError('resumed accepted missing independent review')
        normalized=export_plan(plan,source_cache,args.output/'dataset')
        if review is None:
            normalized.setdefault('validation',{})['semantic_validation']='not_run'
            normalized['validation_status']='source_and_structure_checked; behavioral_and_semantic_validation_not_run'
        atomic_json(args.output/'dataset'/'private'/(normalized['task_id']+'.json'),normalized)
        accepted[path]=normalized
    for imported_path in args.additional_accepted:
        for plan in load_rows(imported_path):
            if args.generation_only:
                accepted[plan['seed_file']]=unvalidated_plan(validate_plan(plan,source_cache,require_verification=False))
                continue
            if plan['seed_file'] in existing_paths: raise ValueError('import overlaps existing seed')
            review=plan.get('semantic_review')
            if review is not None:
                validate_review(review)
                if review.get('approved') is not True or not review.get('source'):raise ValueError('import has invalid independent review')
            elif not args.skip_semantic_review:
                raise ValueError('import requires independently approved semantic_review with source')
            normalized=export_plan(plan,source_cache,args.output/'dataset')
            if review is None:
                normalized.setdefault('validation',{})['semantic_validation']='not_run'
                normalized['validation_status']='source_and_structure_checked; behavioral_and_semantic_validation_not_run'
            atomic_json(args.output/'dataset'/'private'/(normalized['task_id']+'.json'),normalized)
            accepted[plan['seed_file']]=normalized
    all_initial=[*existing,*accepted.values()]
    if len({r['seed_file'] for r in all_initial})!=len(all_initial):raise ValueError('duplicate initial seed')
    if len({r['task_id'] for r in all_initial})!=len(all_initial):raise ValueError('duplicate initial task_id')
    initial_counts = Counter(r['task_type'] for r in all_initial)
    if any(initial_counts[k] > targets[k] for k in KINDS):raise ValueError('initial accepted exceeds target quota')
    write_rows(accepted_path,accepted.values())
    failures_path = args.output / 'rejected.jsonl'
    failures = {r['seed_file']:r for r in load_rows(failures_path)} if failures_path.exists() else {}
    failures.update(constraint_rejections)
    write_rows(failures_path,failures.values())
    resolved_rejections={path:record for path,record in failures.items() if path in accepted}
    if resolved_rejections:
        write_rows(args.output/'rejection_history'/('resolved-by-reviewed-import-'+str(time.time_ns())+'.jsonl'),resolved_rejections.values())
        for path in resolved_rejections:failures.pop(path,None)
        write_rows(failures_path,failures.values())
    blocked_task_types = defaultdict(set)
    if args.retry_rejected:
        # Recover earlier failed types too, so subsequent attempts cannot cycle back.
        history_records = []
        for history_file in sorted((args.output/'rejection_history').glob('rejected-*.jsonl')):
            history_records.extend(load_rows(history_file))
        history_records.extend(failures.values())
        blocked_task_types = failed_task_types(history_records)
    if args.retry_rejected and failures:
        retryable={path:record for path,record in failures.items() if record.get('state')!='dedup_rejected'}
        if retryable:
            write_rows(args.output/'rejection_history'/('rejected-'+str(time.time_ns())+'.jsonl'),retryable.values())
        failures={path:record for path,record in failures.items() if record.get('state')=='dedup_rejected'}
        write_rows(failures_path,failures.values())
    pending_path = args.output / 'pending_dependencies.jsonl'
    deferred_plans = {r['seed_file']:r for r in load_rows(pending_path)} if pending_path.exists() else {}
    routing_path = args.output / 'routing.jsonl'
    routing = {r['file_path']:r for r in load_rows(routing_path)} if routing_path.exists() else {}
    def counts(): return Counter(r['task_type'] for r in [*existing,*accepted.values()])
    def save_progress(state):
        atomic_json(args.output / 'progress.json', {'state':state,'counts':dict(counts()),'target_counts':None if args.all_candidates else targets,'selection_mode':'available' if args.all_candidates else 'quota','routed':len(routing),'accepted_new':len(accepted),'rejected':len(failures),'pending_dependencies':len(deferred_plans),'updated_at':time.time(),'behavioral_validation':'not_run','semantic_review':'not_run' if args.skip_semantic_review else 'independent_codex'})
    save_progress('planning_preparing' if args.skip_routing else 'routing_preparing')
    def run(job): return run_codex_job(job,root=args.output,codex=args.codex,timeout=args.timeout,retries=args.retries, **({'api_config': args.api_config} if args.api_config is not None else {}))
    def job_for(stage, kind, rows):
        key = stage + '-' + (kind or 'all') + '-' + hashlib.sha256('\n'.join(r['file_path'] for r in rows).encode()).hexdigest()[:16]
        if stage == 'routing':
            prompt = build_routing_prompt(
                rows, args.source_root, args.routing_source_chars,
                taxonomy=taxonomy, software=args.software,
                requested_task_type=args.routing_target_kind,
            )
            packets = []
        else:
            packets = planning_packets(
                kind, rows, classified, args.source_root, args.planning_source_chars,
                material_index if kind == 'feature_implementation' else None,
                source_cache=source_cache, dependency_inventory=inventory,
                software=args.software,
            )
            prompt = build_planning_prompt(
                kind, rows, classified, args.source_root, packets=packets,
                software=args.software, source_cache=source_cache,
                dependency_inventory=inventory,
            )
        job={'key':key,'prompt':prompt,'response_key':'decisions' if stage=='routing' else 'plans','expected_paths':[r['file_path'] for r in rows], 'cwd':str(args.source_root.resolve())}
        if stage == 'routing':
            job['taxonomy'] = taxonomy
            job['requested_task_type'] = args.routing_target_kind
        return job, packets
    if not args.skip_routing and not args.reroute_candidates:
        recovered=recover_routing_outputs(args.output,candidates,routing,job_for,api_config=args.api_config)
        save_progress('routing_recovered')
        print(json.dumps({'stage':'routing_recovery','recovered':recovered,'routed':len(routing)}),flush=True)
    remaining = [] if args.skip_routing else [
        r for r in candidates
        if (args.reroute_candidates or r['file_path'] not in routing)
        and r['file_path'] not in existing_paths and r['file_path'] not in accepted
    ]
    # Route through the bounded controller; use the routing executor's maximum
    # while keeping planning workers independently configurable.
    routing_args=SimpleNamespace(**vars(args))
    routing_args.stage='routing'
    routing_args.workers=min(args.workers,64)
    routing_errors=[]
    for routing_round in range(args.retries + 2):
        pending=[row for row in remaining if row['file_path'] not in routing]
        if not pending: break
        routing_jobs=[];routing_batches={}
        # Retry only unresolved records, individually after the initial wave.
        batch_size=args.routing_batch_size if routing_round == 0 else 1
        for offset in range(0,len(pending),batch_size):
            batch=pending[offset:offset+batch_size]
            job,_=job_for('routing',None,batch)
            if routing_round: job['key'] += '-retry-' + str(routing_round)
            routing_jobs.append(job)
            routing_batches[job['key']]={row['file_path']:row for row in batch}
        for result in execute_jobs(routing_jobs,routing_args):
            if result.get('discarded_invalid'):
                good = {d['file_path']: d for d in result.get('response', {}).get('decisions', [])}
                for path, decision in good.items():
                    routing[path] = {**routing_batches[result['key']][path], **decision,
                        'review_status': 'codex_reviewed',
                        'codex_provenance': result.get('record_provenance', {}).get(path, {})}
                for path, source in routing_batches[result['key']].items():
                    if path in good: continue
                    routing[path]={**source,'is_suitable':False,'selected_for_task':None,
                        'suitable_task_types':[],'cluster_id':'unassigned','cluster_name':'unassigned',
                        'quality':None,'task_selection_score':0,'reason':result['error'],
                        'selection_reason':'','filter_reasons':['invalid_generation_discarded'],
                        'routing_evidence':[],'review_status':'invalid_generation_discarded',
                        'invalid_count':result['invalid_count'],'policy_log':result['policy_log']}
                routing_errors.append({'key':result['key'],'error':result['error'],
                                       'discarded_invalid':True,'policy_log':result['policy_log']})
                write_rows(routing_path,routing.values());save_progress('routing')
                continue
            if 'error' in result:
                routing_errors.append({'key':result['key'],'error':result['error']})
                continue
            source=routing_batches[result['key']]
            for decision in result['response']['decisions']:
                path=decision['file_path']
                routing[path]={**source[path],**decision,'review_status':'codex_reviewed','codex_provenance':result.get('record_provenance', {}).get(path) or {key:result[key] for key in ('key','engine','prompt_sha256','completed_at','transport_status')}}
            if result.get('record_errors'):
                routing_errors.append({'key':result['key'],'record_errors':result['record_errors']})
            write_rows(routing_path,routing.values());save_progress('routing')
            print(json.dumps({'stage':'routing','round':routing_round,'routed':len(routing)}),flush=True)
        atomic_json(args.output/'routing.batch_errors.json',routing_errors)
        control=json.loads(args.control_file.read_text()) if args.control_file and args.control_file.exists() else {}
        if control.get('stop_routing'):
            save_progress('routing_stopped')
            raise SystemExit(3)
    unresolved=[row['file_path'] for row in remaining if row['file_path'] not in routing]
    atomic_json(args.output/'routing.unresolved.json',unresolved)
    if unresolved:
        save_progress('routing_failed')
        raise RuntimeError(f'{len(unresolved)} routing records unresolved; valid peer records saved')
    if args.balance_routing:
        assigned = balance_routing_assignments(
            routing.values(), counts(), targets,
            excluded_paths=existing_paths | set(accepted),
            rejected_paths=set(failures),
            blocked_task_types=blocked_task_types,
            excluded_hashes={row.get('source_sha256') for row in [*existing, *accepted.values()] if row.get('source_sha256')},
        )
        write_rows(routing_path, routing.values())
        atomic_json(args.output / 'routing.assignment.json', {
            'method': 'codex_suitable_types_global_balance_v1',
            'assigned': dict(assigned),
            'target_counts': targets,
            'duplicate_source_hashes_excluded': sum(
                row.get('quota_assignment_excluded') == 'duplicate_source_sha256' for row in routing.values()
            ),
        })
        save_progress('routing_balanced')
    if args.routing_only:
        save_progress('routing_complete')
        return
    material_state={'mtime':None,'classified':[],'index':None}
    def refresh_planning():
        nonlocal routing
        stamp=routing_path.stat().st_mtime_ns if routing_path.exists() else None
        if args.follow_routing and stamp!=material_state['mtime']:
            routing={r['file_path']:r for r in load_rows(routing_path)} if routing_path.exists() else {}
        if material_state['index'] is None or stamp!=material_state['mtime']:
            classified=[r for r in routing.values() if r.get('cluster_id') and r.get('cluster_id')!='unassigned']
            material_state.update(mtime=stamp,classified=classified,index=MaterialIndex(classified))
        queues={kind:balanced([r for r in routing.values() if r.get('is_suitable') is True and not r.get('quota_assignment_excluded') and r.get('selected_for_task')==kind and r['file_path'] not in accepted and r['file_path'] not in deferred_plans and (r['file_path'] not in failures or failures[r['file_path']].get('state')=='source_unavailable') and r['file_path'] not in existing_paths],source_budget=16000 if kind=='feature_implementation' else 48000) for kind in KINDS}
        return {'queues':queues,'snapshot':(material_state['classified'],material_state['index']),'fully_routed':all(r['file_path'] in routing or r['file_path'] in accepted or r['file_path'] in existing_paths for r in candidates)}
    def read_control():return json.loads(args.control_file.read_text()) if args.control_file and args.control_file.exists() else {}
    batch_errors=[]
    def persist_batch(kind,outcome):
        for draft in outcome.get('pending_dependencies', []):
            deferred_plans[draft['seed_file']] = draft
            failures.pop(draft['seed_file'], None)
        write_rows(pending_path, deferred_plans.values())
        failures.update(outcome['rejected'])
        remaining_capacity = targets[kind] - counts()[kind]
        if len(outcome['accepted']) > remaining_capacity:
            raise ValueError('worker returned more accepted plans than the reserved quota capacity')
        for normalized in outcome['accepted']:
            path=normalized['seed_file']
            try:
                if args.generation_only:
                    accepted[path]=unvalidated_plan(normalized)
                    failures.pop(path,None)
                    continue
                normalized=export_plan(normalized,source_cache,args.output/'dataset')
                if args.skip_semantic_review:
                    normalized['validation']['semantic_validation']='not_run'
                    normalized['validation_status']='source_and_structure_checked; behavioral_and_semantic_validation_not_run'
                else:
                    normalized['validation']['semantic_validation']='codex_reviewed_not_executed'
                    normalized['validation_status']='source_and_structure_validated_codex_reviewed_not_executed'
                atomic_json(args.output/'dataset'/'private'/(normalized['task_id']+'.json'),normalized)
                accepted[path]=normalized
                failures.pop(path,None)
            except (ValueError,OSError,KeyError,TypeError,SyntaxError) as exc:
                failures[path]={'seed_file':path,'task_type':kind,'state':'export_rejected','reason':str(exc),'raw_plan':normalized}
        if 'error' in outcome:
            batch_errors.append({key:outcome.get(key) for key in ('key','stage','error')})
            atomic_json(args.output/'planning.batch_errors.json',batch_errors)
        write_rows(accepted_path,accepted.values());write_rows(failures_path,failures.values());save_progress('planning')
        print(json.dumps({'stage':'planning','counts':dict(counts()),'rejected':len(failures),'batch_error':outcome.get('error')}),flush=True)
    requested_exit=dynamic_planning_scheduler(refresh=refresh_planning,
        process=lambda kind,batch,snapshot:prepare_and_process_batch(
            kind, batch, snapshot, run, source_root=args.source_root,
            source_cache=source_cache, software=args.software,
            dependency_inventory=inventory, max_source_chars=args.planning_source_chars,
            semantic_review=not args.skip_semantic_review and not args.generation_only, retry_tag=args.retry_tag, generation_only=args.generation_only,
        ),
        persist=persist_batch,counts=counts,control=read_control,report=save_progress,
        target=targets,workers=args.workers,batch_size=args.planning_batch_size,
        feature_batch_size=args.feature_batch_size,follow=args.follow_routing)
    combined=[*existing,*accepted.values()]
    write_rows(args.output/'all_plans.jsonl',combined)
    for plan in existing:
        source_hash=plan.get('source_sha256') or next((r['source_sha256'] for r in inventory if r['file_path']==plan['seed_file']),None)
        if not source_hash:raise ValueError('missing source hash for existing plan '+plan['seed_file'])
        ensure_cached(plan['seed_file'],source_hash,args.source_root,source_cache)
        for material in plan.get('retrieval_materials',[]):
            ensure_cached(material['file_path'],material['source_sha256'],args.source_root,source_cache)
        export_plan(plan,source_cache,args.output/'dataset')
    success=all(counts()[k] == targets[k] for k in KINDS)
    if args.all_candidates:
        unresolved=[r['file_path'] for r in routing.values() if r.get('is_suitable') is True and r['file_path'] not in accepted and r['file_path'] not in existing_paths and r['file_path'] not in failures and r['file_path'] not in deferred_plans]
        success=requested_exit in {'complete','insufficient_candidates'} and not unresolved and all(r['file_path'] in routing or r['file_path'] in accepted or r['file_path'] in existing_paths for r in candidates)
    incomplete_state=requested_exit or ('awaiting_more_routing' if args.skip_routing and len(routing)<len(candidates) else 'insufficient_candidates')
    save_progress('complete' if success else incomplete_state)
    if not success:
        print(json.dumps({'state':incomplete_state,'counts':dict(counts()),'target_counts':None if args.all_candidates else targets}),flush=True)
        raise SystemExit(3)


if __name__=='__main__':main()
