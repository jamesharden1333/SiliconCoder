"""Bench selection for the eight additional software groups, using source-aware routing."""
import copy
import json
import os
import re
from pathlib import Path

GROUPS = {'synopsys_vcs': 'Synopsys_VCS', 'pymtl3': 'PyMTL3', 'amaranth': 'Amaranth',
          'myhdl': 'MyHDL', 'migen': 'Migen', 'rtl': 'RTL', 'klayout_drc': 'KLayout_DRC',
          'spice_analog': 'SPICE_Analog'}


def root():
    return Path(os.environ['WORKFLOW_BENCH_V3_ROOT'])


def catalogs():
    result = {}
    for p in (root()/'prompts/benchmarks').glob('*.md'):
        text = p.read_text()
        revision = re.search(r'commit\s+([0-9a-f]{40})', text).group(1)
        if p.stem == 'rule2drc':
            revision += '; dataset snapshot 2026-10-08 (HF commit unverified)'
        result[p.stem] = {'revision': revision, 'rules': text}
    return result


def routing_suffix(software):
    if not os.environ.get('WORKFLOW_BENCH_V3_ROOT') or software not in GROUPS:
        return ''
    routes = json.loads((root()/'software_prompt_routes.json').read_text())
    return '''\nV3 BENCH ROUTING ADDENDUM:
原题型判定保留；在每条decisions中增加benchmark字段。根据当前可见源码选择实际框架、核心能力和最具体bench，不能仅凭目录名。
benchmark为{id,revision,subtask,capability_ids,target_language,target_framework,artifact_kind,coverage_mode}。
revision复制下面目录，capability_ids必须非空且包含具体主能力。subtask从相应bench规则选择，rtllm_v2可使用具体主能力名。
PyMTL3中的PyRTL、Amaranth中的Migen按实际API映射；RTL按实际能力选RTLLM-v2/ArchXBench/ChipBench。普通框架工具、测试包装不算DUT。
若无可靠bench对应，benchmark=null；对三类非debug任务必须拒绝，不能填默认成功。debug保留原任务与软件专属bug规则，benchmark可为null。
不要因为尚未提供Feature三材料而在路由阶段臆造材料；此时只为主源码选bench，三材料成立性仍在plan阶段检查。
本附加条款只做能力筛选，不让你直接输出plan。
STORAGE_GROUP: ''' + GROUPS[software] + '\nROUTES:\n' + json.dumps(routes, ensure_ascii=False) + '\nBENCH_CATALOG:\n' + json.dumps(catalogs(), ensure_ascii=False)


def check_benchmark(b):
    if not isinstance(b, dict) or b.get('id') not in catalogs():
        raise ValueError('v3 routing lacks a recognized benchmark')
    for key in ('revision', 'subtask', 'target_language', 'target_framework', 'artifact_kind', 'coverage_mode'):
        if not isinstance(b.get(key), str) or not b[key]:
            raise ValueError('v3 benchmark missing ' + key)
    catalog = catalogs()[b['id']]
    if b['revision'] != catalog['revision'] or b['coverage_mode'] not in ('direct', 'transfer'):
        raise ValueError('v3 benchmark revision/mode mismatch')
    caps = b.get('capability_ids')
    allowed = set(re.findall(r'\b(?:R[1-7]|A[1-8]|C[1-8]|D[1-7]|N[1-8]|P\d{2})\b', catalog['rules']))
    if not isinstance(caps, list) or not caps or not all(isinstance(c, str) and c in allowed for c in caps):
        raise ValueError('v3 benchmark capability IDs invalid')


def build_prompt(kind, packets, rows, software):
    by_path = {r['file_path']: r for r in rows}
    prompts = []
    for packet in packets:
        b = copy.deepcopy(by_path[packet['seed_file']].get('benchmark'))
        check_benchmark(b)
        packet['v3_benchmark'] = b
        def source(item):
            s = copy.deepcopy(item)
            s.setdefault('source_language', s.get('language'))
            s.update(actual_framework=None, storage_group=GROUPS[software])
            return s
        request = dict(request_id=packet['seed_file'], task_type=kind, benchmark=b,
                       source_packet=source(packet['seed']) if kind != 'feature_implementation' else None,
                       materials=[source(m) for m in packet.get('materials', [])],
                       supporting_sources=[source(m) for m in packet.get('supporting_sources', [])],
                       toolchain={'version': None}, execution_evidence=[],
                       provenance={'training_source_status': 'unknown', 'benchmark_overlap_status': 'unknown',
                                   'notes': ['Collected repositories; provenance/overlap verification not performed.']})
        prompts.append((root()/f'assembled/{kind}__{b["id"]}.md').read_text() + '\nREQUESTS:\n' + json.dumps([request], ensure_ascii=False))
    if len(prompts) != 1:
        raise ValueError('Multi-software v3 requires planning_batch_size=1 to isolate bench prompts')
    return prompts[0]


def validate_alignment(plan, packet, kind):
    from bench_v3_adapter import VERSION
    b = packet['v3_benchmark']
    def require(ok, message):
        if not ok:
            raise ValueError('v3: ' + message)
    require(plan.get('plan_version') == VERSION and plan.get('task_type') == kind and plan.get('benchmark_id') == b['id'], 'task/bench identity')
    a = plan['alignment']
    require(a.get('verification_status') == 'not_run', 'verification status')
    if not plan['is_suitable']:
        require(a.get('screening_decision') == 'rejected' and a.get('rejection_codes'), 'rejection metadata')
        return
    require(a.get('screening_decision') == 'accepted', 'screening decision')
    require(a.get('benchmark_revision') == b['revision'] and a.get('subtask') == b['subtask'], 'revision/subtask')
    require(a.get('coverage_role') == b['coverage_mode'], 'coverage mode')
    require(a.get('release_gate') == 'blocked_provenance', 'unverified source must block release')
    require(all(a['provenance'].get(k) == 'unknown' for k in ('training_source_status', 'benchmark_overlap_status')), 'invented provenance')
    require(bool(plan.get('verification')), 'verification plan missing')
    caps = a['capability_ids']
    check_benchmark({**b, 'capability_ids': caps})
    require(set(b['capability_ids']) <= set(caps), 'requested capabilities missing')
    materials = packet.get('materials', [packet.get('seed')])
    sources = {m['file_path']: m for m in materials + packet.get('supporting_sources', [])}
    evidence = a['evidence']
    require(bool(evidence), 'missing evidence')
    for e in evidence:
        s = sources.get(e['file_path'])
        require(s is not None and s['source_sha256'] == e['source_sha256'], 'evidence hash/path')
        require(e.get('material_id') == s.get('material_id'), 'material identity')
        require(type(e['line_start']) is int and type(e['line_end']) is int and any(seg['line_start'] <= e['line_start'] <= e['line_end'] <= seg['line_end'] for seg in s['source_excerpt']['segments']), 'evidence bounds')
    require(set(caps) <= {e['capability_id'] for e in evidence}, 'capability evidence')
    if kind == 'feature_implementation':
        require({m['material_id'] for m in materials} <= {e['material_id'] for e in evidence}, 'three-material evidence')
    c = a['output_contract']
    require(all(c.get(k) == b[k] for k in ('target_language', 'target_framework', 'artifact_kind')), 'target contract')
    expected = {'code_completion': 'single_contiguous_snippet', 'module_implementation': 'complete_implementation_unit', 'feature_implementation': 'bounded_feature_files'}
    require(c.get('submission_kind') == expected[kind], 'submission kind')
    for key in ('files', 'entrypoints', 'interfaces', 'legal_domain', 'semantic_rules', 'output_format', 'forbidden_changes'):
        require(bool(c.get(key)), 'missing output contract ' + key)
    for basis in a['contract_basis']:
        require(basis['basis'] in (('observed', 'designed') if kind == 'feature_implementation' else ('observed',)), 'invented source behavior')
        require(all(type(i) is int and 0 <= i < len(evidence) for i in basis['evidence_refs']), 'evidence reference')
    cases = a['oracle']['test_cases']; ids = {t['id'] for t in cases}
    require(len(cases) >= 3 and len(ids) == len(cases), 'test cases')
    require(set(caps) <= {c for t in cases for c in t['covers']}, 'capability tests')
    controls = a['oracle']['negative_controls']
    require(len(controls) >= 2 and any(n['remains_buildable'] is True for n in controls), 'semantic negative controls')
    require(all(n['killed_by'] and set(n['killed_by']) <= ids for n in controls), 'negative control references')
    require(a['dependency_readiness']['baseline_evidence'] == [], 'invented execution evidence')
    if b['coverage_mode'] == 'transfer':
        require(a.get('format_alignment') == 'adapted_transfer' and a.get('transfer_gap'), 'transfer disclosure')
