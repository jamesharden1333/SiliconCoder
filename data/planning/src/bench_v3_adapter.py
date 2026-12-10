"""Opt-in SystemC prompt/response adapter; scheduling remains with the workflow."""
import copy
import json
import os
from pathlib import Path

VERSION = 'bench_coding_plan_v3_20261008'
REVISION = 'b4ba3a06759804ec88c26c3cf15b28b9a90b3443'
TASKS = ('code_completion', 'module_implementation', 'feature_implementation')


def enabled(software, kind):
    if __import__('source_first_v4').enabled():
        return False
    return bool(os.environ.get('WORKFLOW_BENCH_V3_ROOT')) and (software == 'systemc' or software in __import__('bench_v3_multi').GROUPS) and kind in TASKS


def build_prompt(kind, packets):
    def source(item):
        result = copy.deepcopy(item)
        result.update(source_language='C++', actual_framework=None, storage_group='SystemC')
        return result
    requests = []
    for packet in packets:
        requests.append(dict(
            request_id=packet['seed_file'], task_type=kind,
            benchmark=dict(id='chipbench', revision=REVISION, subtask='reference_systemc',
                           capability_ids=['C7'], target_language='C++', target_framework='systemc',
                           artifact_kind='reference_model', coverage_mode='direct'),
            source_packet=source(packet['seed']) if kind != 'feature_implementation' else None,
            materials=[source(m) for m in packet.get('materials', [])],
            supporting_sources=[source(m) for m in packet.get('supporting_sources', [])],
            toolchain={'systemc_version': None, 'compiler_version': None}, execution_evidence=[],
            provenance=dict(training_source_status='unknown', benchmark_overlap_status='unknown',
                            notes=['Collected repository source; provenance and benchmark overlap not verified.']),
        ))
    root = Path(os.environ['WORKFLOW_BENCH_V3_ROOT'])
    routes = json.loads((root/'software_prompt_routes.json').read_text())
    route = next(r for r in routes['software_routes'] if r['storage_group'] == 'SystemC')
    prompt_file = routes['benchmark_prompt_sets'][route['default_benchmark']][kind]
    return (root/prompt_file).read_text() + '\nREQUESTS:\n' + json.dumps(requests, ensure_ascii=False)


def normalize(value):
    if value.get('plan_version') != VERSION:
        return value
    if not isinstance(value.get('results'), list):
        raise ValueError('v3 results must be a list')
    plans = []
    for result in value['results']:
        if result['task_type'] not in TASKS or result['benchmark_id'] not in ('chipbench', 'rtllm_v2', 'archxbench', 'pyhdl_eval', 'rule2drc', 'netlistbench'):
            raise ValueError('Unexpected v3 task/benchmark')
        plans.append({**result['plan'], 'seed_file': result['request_id'],
                      'task_type': result['task_type'], 'benchmark_id': result['benchmark_id'],
                      'plan_version': VERSION, 'alignment': result['alignment']})
    return {**value, 'plans': plans}


def validate_alignment(plan, packet, kind):
    """Check references against actual input, without claiming semantic execution."""
    def require(condition, message):
        if not condition:
            raise ValueError('v3: ' + message)
    if 'v3_benchmark' in packet:
        from bench_v3_multi import validate_alignment as check_multi
        return check_multi(plan, packet, kind)
    require(plan.get('plan_version') == VERSION and plan.get('task_type') == kind, 'version/task mismatch')
    alignment = plan['alignment']
    require(alignment.get('verification_status') == 'not_run', 'verification status')
    if not plan['is_suitable']:
        require(alignment.get('screening_decision') == 'rejected' and alignment.get('rejection_codes'), 'rejection metadata')
        return
    require(alignment.get('screening_decision') == 'accepted', 'screening decision')
    require(alignment.get('benchmark_revision') == REVISION and alignment.get('subtask') == 'reference_systemc', 'benchmark identity')
    require(alignment.get('coverage_role') == 'direct' and alignment.get('transfer_gap') is None, 'coverage mode')
    require(alignment.get('task_shape_exception') is None, 'SystemC shape exceptions unsupported')
    require(alignment.get('release_gate') == 'blocked_provenance', 'unverified provenance must block release')
    require(all(alignment.get('provenance', {}).get(k) == 'unknown' for k in ('training_source_status', 'benchmark_overlap_status')), 'invented provenance verification')
    capabilities = alignment.get('capability_ids', [])
    require('C7' in capabilities and set(capabilities) <= {'C4', 'C5', 'C7'}, 'SystemC capability IDs')
    require(bool(plan.get('verification')), 'verification plan missing')
    materials = packet.get('materials', [packet.get('seed')])
    sources = {m['file_path']: m for m in materials + packet.get('supporting_sources', [])}
    evidence = alignment.get('evidence', [])
    require(bool(evidence), 'source evidence missing')
    for item in evidence:
        src = sources.get(item['file_path'])
        require(src is not None and item['source_sha256'] == src['source_sha256'], 'evidence source/hash mismatch')
        require(item.get('material_id') == src.get('material_id'), 'material identity mismatch')
        require(type(item['line_start']) is int and type(item['line_end']) is int and
                any(s['line_start'] <= item['line_start'] <= item['line_end'] <= s['line_end'] for s in src['source_excerpt']['segments']), 'evidence outside supplied window')
    require(set(capabilities) <= {e['capability_id'] for e in evidence}, 'capability without evidence')
    if kind == 'feature_implementation':
        require({m['material_id'] for m in materials} <= {e['material_id'] for e in evidence}, 'missing feature material evidence')
    contract = alignment['output_contract']
    require((contract['target_language'], contract['target_framework'], contract['artifact_kind']) == ('C++', 'systemc', 'reference_model'), 'target mismatch')
    require(contract['submission_kind'] == dict(zip(TASKS, ('single_contiguous_snippet', 'complete_implementation_unit', 'bounded_feature_files')))[kind], 'submission kind')
    for key in ('files', 'entrypoints', 'interfaces', 'legal_domain', 'semantic_rules', 'output_format', 'forbidden_changes'):
        require(bool(contract.get(key)), 'empty output contract: ' + key)
    for basis in alignment['contract_basis']:
        require(basis['basis'] in (('observed', 'designed') if kind == 'feature_implementation' else ('observed',)), 'unsupported designed behavior')
        require(all(type(i) is int and 0 <= i < len(evidence) for i in basis['evidence_refs']), 'invalid evidence index')
    oracle = alignment['oracle']
    cases = oracle['test_cases']
    ids = {c['id'] for c in cases}
    require(len(cases) >= 3 and len(ids) == len(cases), 'oracle needs distinct normal/boundary/negative cases')
    require(set(capabilities) <= {c for case in cases for c in case['covers']}, 'untested capabilities')
    controls = oracle['negative_controls']
    require(len(controls) >= 2 and any(c['remains_buildable'] is True for c in controls), 'semantic negative control missing')
    require(all(c['killed_by'] and set(c['killed_by']) <= ids for c in controls), 'invalid oracle references')
    require(alignment['dependency_readiness']['baseline_evidence'] == [], 'invented execution evidence')
