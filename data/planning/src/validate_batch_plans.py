#!/usr/bin/env python3
"""Source-grounded structural checks and public/private export; never execution proof.

Source roots mirror seed_file paths. Planner-supplied excerpts/hashes are checked,
not silently corrected. Missing derived values may be filled from exact line spans.
"""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
import ast
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re

from software_context import SOFTWARE_CONTEXTS, SOFTWARE_DEBUG_PRESETS

KINDS = ('debug', 'code_completion', 'module_implementation', 'feature_implementation')
PUBLIC_FIELDS = ('task_id', 'software', 'task_type', 'title', 'task_description',
                 'expected_behavior', 'difficulty', 'verification', 'constraints',
                 'focus_symbols', 'target_scope', 'feature_scope', 'execution_requirements')

SLANG_PLAN_FIELD_ORDER = {
    'debug': (
        'task_id', 'seed_id', 'seed_file', 'cluster_id', 'cluster_name', 'task_type',
        'debug_subtype', 'difficulty', 'title', 'task_description', 'expected_behavior',
        'verification', 'constraints', 'focus_symbols', 'target_scope', 'ground_truth',
        'is_suitable', 'unsuitable_reason', 'planner', 'bug_count', 'debug_subtypes',
        'mutation_strategy', 'source_sha256', 'software', 'supporting_sources',
        'unresolved_direct_dependencies', 'execution_requirements', 'codex_provenance',
        'source_evidence_windows', 'validation', 'validation_status', 'semantic_review',
        're_review_provenance',
    ),
    'code_completion': (
        'task_id', 'seed_id', 'seed_file', 'cluster_id', 'cluster_name', 'task_type',
        'difficulty', 'title', 'task_description', 'expected_behavior', 'verification',
        'constraints', 'focus_symbols', 'target_scope', 'ground_truth', 'is_suitable',
        'unsuitable_reason', 'planner', 'completion_strategy', 'source_sha256', 'software',
        'supporting_sources', 'unresolved_direct_dependencies', 'execution_requirements',
        'codex_provenance', 'source_evidence_windows', 'validation', 'validation_status',
        'semantic_review',
    ),
    'module_implementation': (
        'task_id', 'seed_id', 'seed_file', 'cluster_id', 'cluster_name', 'task_type',
        'difficulty', 'title', 'task_description', 'expected_behavior', 'verification',
        'constraints', 'focus_symbols', 'target_scope', 'implementation_strategy',
        'ground_truth', 'is_suitable', 'unsuitable_reason', 'planner', 'scaffold_contract',
        'source_sha256', 'software', 'supporting_sources', 'unresolved_direct_dependencies',
        'execution_requirements', 'codex_provenance', 'source_evidence_windows', 'validation',
        'validation_status', 'structural_metadata_correction', 'semantic_review',
        're_review_provenance',
    ),
    'feature_implementation': (
        'task_id', 'seed_id', 'seed_file', 'cluster_id', 'cluster_name', 'task_type',
        'difficulty', 'title', 'task_description', 'expected_behavior', 'verification',
        'constraints', 'focus_symbols', 'implementation_strategy', 'is_suitable',
        'unsuitable_reason', 'planner', 'retrieval_materials', 'learning_summary',
        'coherence_rationale', 'material_learnings', 'feature_scope', 'source_sha256',
        'software', 'supporting_sources', 'unresolved_direct_dependencies',
        'execution_requirements', 'codex_provenance', 'validation', 'validation_status',
        'semantic_review',
    ),
}


def order_plan_fields(plan):
    """Use Slang's canonical top-level order and retain extra fields at the end."""
    preferred = SLANG_PLAN_FIELD_ORDER.get(plan.get('task_type'), ())
    ordered = {key: plan[key] for key in preferred if key in plan}
    ordered.update((key, value) for key, value in plan.items() if key not in ordered)
    return ordered


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def field_text(obj, key):
    require(nonempty(obj.get(key)), f'{key}: required nonempty text')


def text_list(obj, key, minimum=1):
    value = obj.get(key)
    require(isinstance(value, list) and len(value) >= minimum and all(nonempty(x) for x in value),
            f'{key}: expected at least {minimum} nonempty strings')


def debug_types(software):
    profiles = (p for presets in SOFTWARE_DEBUG_PRESETS.values() for p in presets) if __import__('source_first_v4').enabled() else SOFTWARE_DEBUG_PRESETS.get(software, ())
    return {
        tuple(candidate.split('/', 1))
        for preset in profiles
        for candidate in preset['candidate_types']
    }


def source_text(root, filename):
    require(nonempty(filename), 'source file path required')
    root = Path(root).resolve()
    path = (root / filename).resolve()
    require(path.is_relative_to(root), f'source path escapes source root: {filename}')
    return path.read_bytes().decode('utf-8', errors='replace')


def derived(obj, key, value):
    if key in obj and obj[key] is not None:
        require(obj[key] == value, f'{key}: supplied value differs from source-derived value')
    obj[key] = value


def line_span(obj, lines):
    a, b = obj.get('line_start'), obj.get('line_end')
    require(type(a) is int and type(b) is int and 1 <= a <= b <= len(lines), 'invalid inclusive source line range')
    raw = ''.join(lines[a - 1:b])
    derived(obj, 'correct_code_excerpt', raw)
    derived(obj, 'correct_code_sha256', digest(raw))
    return a, b


def check_evidence_windows(plan, spans):
    """Verify planned ranges were wholly visible to the planner, when recorded."""
    windows = plan.get('source_evidence_windows')
    if windows is None:
        return 'not_provided'
    require(isinstance(windows, list) and bool(windows), 'source_evidence_windows must be a nonempty list')
    ranges = []
    for window in windows:
        require(isinstance(window, dict), 'evidence window must be an object')
        a, b = window.get('line_start'), window.get('line_end')
        require(type(a) is int and type(b) is int and 1 <= a <= b, 'invalid evidence window range')
        ranges.append((a, b))
    for a, b in spans:
        require(any(x <= a <= b <= y for x, y in ranges),
                f'planned source range {a}-{b} was not wholly visible in one evidence window')
    return 'passed'


def symbol_basename(name):
    """Extract a declaration token without treating parameter scopes as owners."""
    operator = re.search(r'\boperator\s*(?:\(\)|\[\]|[^()]*)', name)
    if operator:
        return operator.group().strip()
    # Drop the signature before looking at namespace/class qualification: a
    # parameter such as ns::Value must not become the purported symbol name.
    declaration = name.split('(', 1)[0].strip()
    return declaration.rsplit('::', 1)[-1].rsplit('.', 1)[-1].rsplit('#', 1)[-1].strip()


def focus_declaration(symbol, lines, suffix):
    """Check name evidence near a declaration; this deliberately is not a parser."""
    line = symbol['declaration_line']
    window = ''.join(lines[max(0, line - 2):min(len(lines), line + 12)])
    name = symbol_basename(symbol['name'])
    # Operator spellings and escaped HDL identifiers cannot use word boundaries.
    pattern = re.escape(name)
    if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*', name):
        pattern = r'(?<![\w$])' + pattern + r'(?![\w$])'
    flags = re.I if suffix in ('.vhd', '.vhdl') else 0
    require(re.search(pattern, window, flags) is not None,
            f'focus symbol {symbol["name"]} absent near declaration line {line}')


def placeholder(suffix, indent):
    if suffix == '.py':
        return indent + 'pass  # TODO: implement preserved interface\n'
    if suffix in ('.vhd', '.vhdl'):
        return indent + '-- TODO: implement preserved interface\n'
    return indent + '/* TODO: implement preserved interface */\n'


def complete_symbol(plan, source, a, b):
    """Conservative syntax evidence, not semantic proof or a substitute for parsing."""
    gt = plan['ground_truth']
    target = gt.get('target_symbol', {})
    field_text(target, 'kind')
    field_text(target, 'name')
    require(target['name'] == plan['focus_symbols'][0]['name'], 'target symbol differs from primary focus')
    declaration_line = plan['focus_symbols'][0]['declaration_line']
    require(a <= declaration_line <= b, 'module focus declaration must lie inside complete symbol range')
    raw = gt['correct_code_excerpt']
    if Path(plan['seed_file']).suffix == '.py':
        tree = ast.parse(source)
        name = target['name'].split('.')[-1]
        nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                 and n.name == name and n.lineno == declaration_line
                 and min([n.lineno] + [d.lineno for d in n.decorator_list]) == a and n.end_lineno == b]
        require(len(nodes) == 1, 'module range is not a complete Python symbol')
        return 'python_ast_exact_symbol_range'
    suffix = Path(plan['seed_file']).suffix.lower()
    if suffix in ('.vhd', '.vhdl'):
        cleaned = re.sub(r'--[^\n]*|"(?:""|[^"])*"', ' ', raw)
        name = symbol_basename(target['name'])
        require(declaration_line == a, 'VHDL symbol must start at its declaration')
        declaration = re.search(r'\b(architecture|entity|package\s+body|package|function|procedure|process)\b', cleaned, re.I)
        require(declaration is not None, 'VHDL range lacks supported natural symbol declaration')
        kind = re.sub(r'\s+', ' ', declaration.group().lower())
        require(kind != 'entity', 'VHDL entity declaration alone is not an implementation module')
        require(kind != 'package', 'VHDL package declaration alone is not an implementation module')
        # Endings may omit kind, name, or both. Inner end if/case/loop may
        # never serve as the terminal delimiter of an outer natural unit.
        tail = re.search(r'\bend\b([^;]*);\s*$', cleaned, re.I)
        require(tail is not None, 'VHDL range lacks terminal end statement')
        ending = re.sub(r'\s+', ' ', tail.group(1).strip()).lower()
        allowed = ('', name.lower(), kind, kind + ' ' + name.lower())
        if kind == 'package body':
            allowed += ('package', 'package ' + name.lower())
        require(ending in allowed, 'VHDL terminal statement does not close target symbol')
        header = cleaned[:cleaned.lower().find('begin')] if re.search(r'\bbegin\b', cleaned, re.I) else cleaned[:tail.start()]
        require(re.search(r'(?<![\w])' + re.escape(name) + r'(?![\w])', header, re.I) is not None,
                'VHDL target name absent from declaration')
        if kind != 'package body':
            require(re.search(r'\bbegin\b', cleaned, re.I) is not None, 'VHDL implementation requires begin')
        return 'vhdl_declaration_and_terminal_statement_only'
    # Remove comments and literals before checking structural delimiters.
    cleaned = re.sub(r'/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"', lambda m: ''.join('\n' if c == '\n' else ' ' for c in m.group()), raw, flags=re.S)
    sv_pairs = {'module': 'endmodule', 'interface': 'endinterface', 'package': 'endpackage',
                'function': 'endfunction', 'task': 'endtask', 'class': 'endclass', 'program': 'endprogram'}
    if Path(plan['seed_file']).suffix.lower() in ('.sv', '.svh', '.v', '.vh'):
        require(declaration_line == a, 'SV symbol must start at its declaration')
        pair = re.search(r'\b(module|interface|package|function|task|class|program)\b', cleaned)
        require(pair is not None, 'SV module range lacks natural symbol declaration')
        end = sv_pairs[pair.group()]
        require(re.search(r'\b' + end + r'\b\s*(?::\s*\w+)?\s*$', cleaned) is not None,
                'SV module range lacks matching terminal keyword')
        return 'sv_declaration_and_terminal_keyword_only'
    require(suffix in ('.c', '.cc', '.cpp', '.cxx', '.h', '.hh', '.hpp', '.hxx', '.rs', '.js', '.ts', '.java', '.cs', '.go'),
            f'module symbol boundary check unsupported for {suffix or "extensionless source"}')
    if suffix == '.rs':
        cleaned = re.sub(r'r(#+)".*?"\1', ' ', cleaned, flags=re.S)
    opening = cleaned.find('{')
    require(opening >= 0, 'module range lacks implementation opening brace')
    header = cleaned[:opening]
    opening_line = a + header.count('\n')
    require(a <= declaration_line <= opening_line and declaration_line - a <= 20,
            'module declaration must occur within a bounded pre-body signature')
    require(not re.search(r'^\s*#', header, re.M), 'conditional/preprocessor declaration prefix unsupported')
    require(';' not in header and '}' not in header,
            'module signature prefix contains a separate declaration or symbol')
    name = symbol_basename(target['name'])
    declared_line = cleaned.splitlines()[declaration_line - a]
    require(name in declared_line or (declaration_line == a and name in header
            and opening_line - a <= 20), 'module focus line does not contain target name or start its bounded signature')
    depth = 0
    close = None
    for i, char in enumerate(cleaned[opening:], opening):
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                close = i
                break
    require(close is not None and re.fullmatch(r'\s*;?\s*', cleaned[close + 1:]) is not None,
            'module range does not end at its first balanced implementation boundary')
    name = symbol_basename(target['name'])
    require(name in cleaned[:opening], 'target name absent from declaration')
    return 'lexical_balanced_symbol_boundary_only'


def validate_supporting_sources(plan, source_root):
    supporting = plan.get('supporting_sources', [])
    require(isinstance(supporting, list), 'supporting_sources must be a list')
    require(plan['task_type'] != 'feature_implementation' or not supporting,
            'feature tasks must not expose repository supporting source files')
    seen = {(Path(source_root) / plan['seed_file']).resolve()}
    gt = plan.get('ground_truth', {})
    targets = gt.get('mutations', []) if plan['task_type'] == 'debug' else [gt]
    checked, short = [], []
    for target in targets:
        excerpt = target.get('correct_code_excerpt')
        if nonempty(excerpt):
            (checked if len(excerpt.splitlines()) >= 8 else short).append(excerpt)
    for item in supporting:
        require(isinstance(item, dict), 'supporting source must be an object')
        path = item.get('file_path')
        require(nonempty(path), 'supporting source file_path required')
        relative = Path(path)
        require(not relative.is_absolute() and '..' not in relative.parts,
                'supporting source path must be a safe relative path')
        resolved = (Path(source_root) / relative).resolve()
        require(resolved not in seen, 'supporting sources must be distinct and exclude the seed')
        seen.add(resolved)
        source = source_text(source_root, path)
        require(item.get('source_sha256') == digest(source), 'supporting source hash mismatch: ' + path)
        require(not any(excerpt in source for excerpt in checked),
                'source_ambiguity: supporting source contains complete private answer excerpt: ' + path)
    if supporting:
        requirements = plan.get('execution_requirements', {})
        if not isinstance(requirements, dict):
            requirements = {'model_requirements': requirements}
        plan['execution_requirements'] = {
            **requirements,
            'toolchain_status': 'not_prepared',
            'build_validation': 'not_run',
            'supporting_source_files': [item['file_path'] for item in supporting],
            'note': '附带已核对哈希的直接依赖源码；未证明依赖齐全、构建可执行或行为验收通过。',
        }
    return {'count': len(supporting), 'hashes': 'passed',
            'long_private_excerpt_disclosure_check': 'passed',
            'short_private_excerpt_disclosure_check': 'requires_semantic_review' if supporting and short else 'not_applicable'}


def validate_plan(plan, source_root, *, require_verification=True):
    """Return a normalized copy or raise ValueError; never mutate the input."""
    p = deepcopy(plan)
    require(isinstance(p, dict), 'plan must be an object')
    # Templates historically did not constrain prose to strings. Preserve every
    # submitted item in order, without inventing or repairing planning content.
    for key in ('title', 'task_description', 'expected_behavior', 'target_scope',
                'completion_strategy', 'implementation_strategy', 'mutation_strategy',
                'feature_scope', 'coherence_rationale'):
        value = p.get(key)
        if isinstance(value, list):
            require(bool(value) and all(nonempty(item) for item in value), f'{key}: prose list must contain nonempty strings')
            p[key] = '\n'.join(value)
    if isinstance(p.get('target_scope'), dict):
        require(bool(p['target_scope']), 'target_scope object must not be empty')
        p['target_scope'] = json.dumps(p['target_scope'], ensure_ascii=False, sort_keys=True)
    p['difficulty'] = {'简单': 'easy', '中等': 'medium', '困难': 'hard'}.get(p.get('difficulty'), p.get('difficulty'))
    kind = p.get('task_type')
    require(kind in KINDS, 'unknown task_type')
    for key in ('task_id', 'seed_id', 'seed_file', 'software', 'title', 'task_description', 'expected_behavior'):
        field_text(p, key)
    require(p['software'] in SOFTWARE_CONTEXTS, 'unsupported software')
    require(p.get('is_suitable') is True and p.get('unsuitable_reason') is None, 'only suitable plans accepted')
    require(p.get('difficulty') in ('easy', 'medium', 'hard'), 'invalid difficulty')
    if require_verification and kind != 'debug':
        text_list(p, 'verification', 5 if kind == 'feature_implementation' else 4)
    text_list(p, 'constraints')
    focus = p.get('focus_symbols')
    require(isinstance(focus, list) and bool(focus), 'focus_symbols required')
    for symbol in focus:
        field_text(symbol, 'kind')
        field_text(symbol, 'name')
    checks = {'source_evidence': 'passed', 'structural_checks': 'passed',
              'behavioral_validation': 'not_run', 'semantic_validation': 'not_run',
              'build_validation': 'not_run'}
    if kind == 'feature_implementation':
        require('ground_truth' not in p, 'feature plans must not save ground_truth')
        require(p['difficulty'] in ('medium','hard') if p.get('plan_version') == 'source_first_bench_inspired_v4' else p['difficulty'] == 'hard', 'invalid feature difficulty')
        for key in ('feature_scope', 'implementation_strategy', 'coherence_rationale'):
            field_text(p, key)
        for symbol in focus:
            field_text(symbol, 'responsibility')
        learn = p.get('learning_summary')
        require(isinstance(learn, dict), 'learning_summary required')
        for key in ('shared_capabilities', 'complementary_capabilities', 'interface_patterns', 'edge_cases', 'verification_ideas'):
            if require_verification or key != 'verification_ideas':
                text_list(learn, key)
        materials = p.get('retrieval_materials')
        require(isinstance(materials, list) and len(materials) == 3, 'feature requires exactly three materials')
        require(len({m['file_path'] for m in materials}) == 3, 'feature materials must use distinct files')
        require(materials[0]['file_path'] == p['seed_file'], 'first material must be seed')
        ids = []
        missing = []
        for m in materials:
            field_text(m, 'material_id')
            field_text(m, 'function_summary')
            require(m.get('source_sha256') == digest(source_text(source_root, m['file_path'])), 'material source hash mismatch')
            ids.append(m['material_id'])
            if not all(nonempty(m.get(key)) for key in ('cluster_id', 'cluster_name', 'relation_to_anchor')):
                missing.append(m['material_id'])
            elif m is materials[0]:
                require(m['relation_to_anchor'] == 'anchor', 'seed material relation must be anchor')
            else:
                relation = 'same_class' if m['cluster_id'] == materials[0]['cluster_id'] else 'cross_class'
                require(m['relation_to_anchor'] == relation, 'material category relation mismatch')
        require(len(set(ids)) == 3, 'duplicate material IDs')
        rows = p.get('material_learnings')
        require(isinstance(rows, list) and len(rows) == 3 and {r.get('material_id') for r in rows} == set(ids),
                'material_learnings must cover every material exactly once')
        material_hashes = {m['material_id']: m['source_sha256'] for m in materials}
        for row in rows:
            for key in ('observed_capability', 'influence_on_task', 'boundary_or_failure'):
                field_text(row, key)
            if row.get('source_sha256') is not None:
                require(row['source_sha256'] == material_hashes[row['material_id']],
                        'material learning source hash differs from retrieval material')
        checks['material_category_metadata_missing'] = missing
    else:
        source = source_text(source_root, p['seed_file'])
        lines = source.splitlines(keepends=True)
        field_text(p, 'target_scope')
        for symbol in focus:
            n = symbol.get('declaration_line')
            require(type(n) is int and 1 <= n <= len(lines), 'invalid focus declaration line')
            focus_declaration(symbol, lines, Path(p['seed_file']).suffix.lower())
        evidence_spans = [(symbol['declaration_line'], symbol['declaration_line']) for symbol in focus]
        gt = p.get('ground_truth')
        require(isinstance(gt, dict), 'ground_truth required')
        require(gt.get('source_file') == p['seed_file'], 'GT source file differs from seed')
        require(gt.get('source_sha256') == digest(source), 'source hash mismatch')
        if require_verification and kind != 'debug':
            field_text(gt, 'verification_oracle')
        if kind == 'debug':
            field_text(p, 'mutation_strategy')
            mutations = gt.get('mutations')
            require(isinstance(mutations, list) and 1 <= len(mutations) <= 3,
                    'debug requires one to three mutations')
            require(p.get('bug_count') == gt.get('bug_count') == len(mutations), 'inconsistent bug counts')
            allowed_types = debug_types(p.get('software'))
            require(bool(allowed_types), 'missing software Debug presets')
            spans = []
            for m in mutations:
                spans.append(line_span(m, lines))
                combined=m.get('family')
                if isinstance(combined,str) and '/' in combined:
                    family,subtype=combined.split('/',1)
                    if subtype==m.get('subtype') and (family,subtype) in allowed_types:
                        m['family']=family
                        p['debug_families']=[x.get('family') for x in mutations]
                        p['debug_family']=mutations[0].get('family')
                require((m.get('family'), m.get('subtype')) in allowed_types, 'mutation type is not allowed by software presets')
                for key in ('mutation_description', 'correct_behavior', 'observable_failure'):
                    field_text(m, key)
                if 'buggy_code_excerpt' not in m:
                    old, new = m.get('old'), m.get('new')
                    require(nonempty(old) and isinstance(new, str) and m['correct_code_excerpt'].count(old) == 1,
                            'missing buggy excerpt requires unique explicit old/new replacement')
                    m['buggy_code_excerpt'] = m['correct_code_excerpt'].replace(old, new, 1)
                require(isinstance(m['buggy_code_excerpt'], str) and m['correct_code_excerpt'] != m['buggy_code_excerpt'], 'mutation must change code')
                derived(m, 'buggy_code_sha256', digest(m['buggy_code_excerpt']))
            evidence_spans.extend(spans)
            spans.sort()
            require(all(x[1] < y[0] for x, y in zip(spans, spans[1:])), 'mutations overlap')
            families = [m['family'] for m in mutations]
            subtypes = [m['subtype'] for m in mutations]
            require(p.get('debug_families') == families and p.get('debug_family') == families[0],
                    'debug family metadata mismatch')
            require(p.get('debug_subtypes') == subtypes and p.get('debug_subtype') == subtypes[0],
                    'debug subtype metadata mismatch')
            for m in sorted(mutations, key=lambda m: m['line_start'], reverse=True):
                lines[m['line_start'] - 1:m['line_end']] = [m['buggy_code_excerpt']]
            derived(gt, 'buggy_source_sha256', digest(''.join(lines)))
            checks['single_semantic_change_per_mutation'] = 'not_verified'
        else:
            a, b = line_span(gt, lines)
            evidence_spans.append((a, b))
            if kind == 'code_completion':
                field_text(p, 'completion_strategy')
                short = p.get('plan_version') == 'source_first_bench_inspired_v4' and b-a+1 < 8
                if short:
                    field_text(p, 'short_unit_reason'); field_text(p, 'discriminating_case')
                require((1 if short else 8) <= b - a + 1 <= 40, 'completion must span a supported contiguous interval')
                require(gt.get('answer_type') == 'contiguous_code_completion', 'invalid completion answer_type')
                field_text(gt, 'blank_replacement')
                require(gt['blank_replacement'].count('TODO') == 1, 'completion requires one TODO marker')
            else:
                field_text(p, 'implementation_strategy')
                require(gt.get('answer_type') == 'complete_symbol_implementation', 'invalid module answer_type')
                checks['symbol_boundary_check'] = complete_symbol(p, source, a, b)
                scaffold = p.get('scaffold_contract')
                require(isinstance(scaffold, dict), 'scaffold_contract required')
                field_text(scaffold, 'preserve')
                x, y = scaffold.get('remove_body_line_start'), scaffold.get('remove_body_line_end')
                require(type(x) is int and type(y) is int and a < x <= y <= b, 'body removal must lie within symbol after declaration')
                evidence_spans.append((x, y))
                if Path(p['seed_file']).suffix != '.py':
                    require(y < b, 'body removal must preserve closing delimiter')
                if 'blank_replacement' not in scaffold:
                    indent = re.match(r'\s*', lines[x - 1]).group().rstrip('\r\n')
                    scaffold['blank_replacement'] = placeholder(Path(p['seed_file']).suffix.lower(), indent)
                require(scaffold['blank_replacement'].count('TODO') == 1, 'module requires one TODO marker')
        checks['source_evidence_window_check'] = check_evidence_windows(p, evidence_spans)
    checks['supporting_sources'] = validate_supporting_sources(p, source_root)
    p['validation'] = checks
    p['validation_status'] = 'source_and_structure_checked; behavioral_and_semantic_validation_not_run'
    return order_plan_fields(p)


def public_source(plan, source_root):
    kind = plan['task_type']
    if kind == 'feature_implementation':
        return None
    lines = source_text(source_root, plan['seed_file']).splitlines(keepends=True)
    gt = plan['ground_truth']
    if kind == 'debug':
        for m in sorted(gt['mutations'], key=lambda m: m['line_start'], reverse=True):
            lines[m['line_start'] - 1:m['line_end']] = [m['buggy_code_excerpt']]
    elif kind == 'code_completion':
        lines[gt['line_start'] - 1:gt['line_end']] = [gt['blank_replacement']]
        # A source file may contain the same private completion excerpt in a
        # second helper/function.  Do not expose that duplicate copy in the
        # public artifact either; replace every remaining exact occurrence.
        rendered = ''.join(lines)
        excerpt = gt.get('correct_code_excerpt')
        if isinstance(excerpt, str) and len([line for line in excerpt.splitlines() if line.strip()]) >= 8:
            rendered = rendered.replace(excerpt, gt['blank_replacement'])
        return rendered
    else:
        sc = plan['scaffold_contract']
        lines[sc['remove_body_line_start'] - 1:sc['remove_body_line_end']] = [sc['blank_replacement']]
    return ''.join(lines)


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def export_plan(plan, source_root, output):
    """Validate then export; returns normalized plan. Public fields are allowlisted."""
    p = validate_plan(plan, source_root)
    require(re.fullmatch(r'[A-Za-z0-9_.-]+', p['task_id']) is not None, 'unsafe task_id')
    output = Path(output)
    public = {key: deepcopy(p[key]) for key in PUBLIC_FIELDS if key in p}
    if p['task_type'] == 'debug':
        for symbol in public['focus_symbols']:
            symbol.pop('declaration_line', None)
    if p['task_type'] in ('feature_implementation', 'module_implementation'):
        public['implementation_strategy'] = p['implementation_strategy']
    text = public_source(p, source_root)
    if text is not None:
        filename = Path(p['seed_file']).name
        target = output / 'public' / p['task_id'] / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode('utf-8'))
        public['source_file'] = filename
    if p.get('supporting_sources'):
        mapping = []
        for item in p['supporting_sources']:
            relative = Path('supporting') / item['file_path']
            target = output / 'public' / p['task_id'] / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source_text(source_root, item['file_path']).encode('utf-8'))
            mapping.append({'file_path': item['file_path'], 'public_file': relative.as_posix(),
                            'source_sha256': item['source_sha256']})
        public['supporting_source_files'] = mapping
    review = p.get('semantic_review')
    if (isinstance(review, dict) and review.get('approved') is True
            and review.get('issues') == [] and nonempty(review.get('evidence_summary'))
            and nonempty(review.get('source'))):
        p['validation']['semantic_validation'] = 'codex_reviewed_not_executed'
        p['validation_status'] = 'source_and_structure_validated_codex_reviewed_not_executed'
    write_json(output / 'private' / (p['task_id'] + '.json'), p)
    write_json(output / 'public' / p['task_id'] / 'task.json', public)
    return p


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plans', type=Path, nargs='+', required=True)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--per-task', type=int)
    args = parser.parse_args()
    plans = []
    seen_ids, seen_seeds = set(), set()
    for path in args.plans:
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                p = validate_plan(json.loads(line), args.source_root)
                require(p['task_id'] not in seen_ids, 'duplicate task_id')
                require(p['seed_file'] not in seen_seeds, 'duplicate seed file')
                seen_ids.add(p['task_id'])
                seen_seeds.add(p['seed_file'])
                plans.append(p)
            except (ValueError, KeyError, TypeError, OSError, SyntaxError) as error:
                raise SystemExit(f'{path}:{number}: {error}') from error
    counts = Counter(p['task_type'] for p in plans)
    if args.per_task is not None:
        require(all(counts[k] == args.per_task for k in KINDS), f'wrong per-task counts: {dict(counts)}')
    for plan in plans:
        export_plan(plan, args.source_root, args.output)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / 'plans.jsonl').write_text(''.join(json.dumps(p, ensure_ascii=False) + '\n' for p in plans))
    write_json(args.output / 'validation_report.json', {'counts': dict(counts), 'total': len(plans),
               'structural_checks': 'passed', 'behavioral_validation': 'not_run', 'semantic_validation': 'not_run',
               'checks': [{'task_id': p['task_id'], **p['validation']} for p in plans]})
    print(json.dumps({'validated': len(plans), 'counts': dict(counts), 'behavioral_validation': 'not_run'}))


if __name__ == '__main__':
    main()
