#!/usr/bin/env python3
"""Preserve and categorize every source before selecting summary inputs.

Role/evidence classification is heuristic. Ambiguous code is retained for review,
never silently dropped. Category directories are hardlinks to a local snapshot.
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
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import xml.etree.ElementTree as ET
from file_context import file_context
from summarize_code import SKIP_DIRS


def classify(path: str, raw: bytes, min_lines: int = 20) -> dict:
    suffix = Path(path).suffix.lower()
    def result(bucket, category, reason, **extra):
        return dict(bucket=bucket, category=category, reason=reason,
                    summary_eligible=bucket == 'eligible', **extra)
    if len(raw) > 2_000_000:
        return result('excluded', 'oversized', 'Source exceeds summarizer size limit; skipped')
    if b'\0' in raw:
        return result('excluded', 'binary', 'NUL byte in source')
    try:
        source = raw.decode('utf-8')
    except UnicodeDecodeError:
        return result('review', 'encoding', 'Non-UTF-8 source requires review')
    language = None
    if suffix in {'.lym', '.lydrc', '.lylvs'} and source.lstrip().startswith('<'):
        try:
            macro = ET.fromstring(source)
            if macro.tag != 'klayout-macro':
                return result('review', 'macro_format', 'Unexpected XML root')
            source = macro.findtext('text') or ''
            language = {'python': 'python', 'ruby': 'ruby'}.get(macro.findtext('interpreter') or '')
        except ET.ParseError:
            return result('review', 'macro_format', 'Could not parse macro XML')
    if not source.strip():
        return result('excluded', 'empty', 'No source code')
    context = file_context(path, source, {'language': language} if language else {})
    role = context['file_role']
    profile = context['source_profile']
    details = dict(language=context['language'], file_role=role, source_profile=profile)
    if role == 'generated_source':
        return result('excluded', 'generated', 'Existing generated-source rule', **details)
    if role == 'build_configuration' or suffix in {'.json', '.yaml', '.yml', '.toml', '.ini', '.cfg', '.pro', '.mk'}:
        return result('excluded', 'configuration_build', 'Configuration or build file', **details)
    if role in {'test_implementation', 'negative_test', 'parser_fixture', 'hdl_testbench', 'test_generator'}:
        return result('excluded', 'tests_fixtures', 'Existing test/fixture role rule', **details)
    behavior = profile['has_behavioral_logic']
    category = role
    if context['language'] == 'python':
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return result('review', 'syntax_or_legacy', 'Python parsing failed; may be legacy syntax', **details)
        # Calls and control flow at module level are executable too (KLayout macros).
        behavior = behavior or any(isinstance(n, (ast.Call, ast.If, ast.For, ast.While, ast.Try, ast.With)) for n in ast.walk(tree))
        if not behavior:
            simple = all(isinstance(n, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign, ast.Expr, ast.Pass)) for n in tree.body)
            if simple:
                values = [n.value for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign, ast.Expr)) and n.value is not None]
                try:
                    for value in values: ast.literal_eval(value)
                except (ValueError, TypeError):
                    simple = False
            if simple:
                return result('excluded', 'configuration_declarations', 'Only imports, literals, or constant assignments', **details)
    if suffix in {'.h', '.hh', '.hpp', '.hxx'}:
        if behavior:
            category = 'header_implementation'
        else:
            # A body may be missed by regex (constructors/operators/lambdas).
            cleaned = re.sub(r'/\*.*?\*/|//[^\n]*', '', source, flags=re.S)
            if '{' not in cleaned:
                return result('excluded', 'declarations_interfaces', 'Header declarations without a body', **details)
            return result('review', 'header_body', 'Header body requires semantic review', **details)
    if suffix in {'.drc', '.lydrc', '.lvs', '.lylvs'}:
        # A suffix alone does not establish executable rule behavior.
        behavior = bool(re.search(r'\b(input|output|width|space|enclosing|overlap|connect|extract_devices|schematic|compare|report|source)\s*\(', source))
        category = 'lvs_rules' if suffix in {'.lvs', '.lylvs'} else 'drc_rules'
    elif role == 'pcell':
        category = 'pcell'
    elif suffix == '.lym':
        category = 'layout_macros'
    elif role == 'automation_script':
        category = 'automation_logic'
    elif role == 'implementation' and category != 'header_implementation':
        category = 'general_implementation'
    if not behavior:
        return result('review', 'unconfirmed_logic', 'No positive implementation evidence; retain for review', **details)
    if profile['significant_lines'] < min_lines:
        return result('excluded', 'short_implementation', f'Below {min_lines} significant lines; preserved separately', **details)
    return result('eligible', category, 'Positive implementation evidence', **details)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=32)
    parser.add_argument('--min-code-lines', type=int, default=20)
    args = parser.parse_args()
    if not args.source_root.is_dir(): raise ValueError('Missing source root')
    if args.output.exists() and any(args.output.iterdir()): raise ValueError('Use a fresh output directory to avoid stale classification')
    args.output.mkdir(parents=True, exist_ok=True)
    root = args.source_root.resolve()
    paths = []
    def walk_error(error):
        raise error
    for current, dirs, names in os.walk(root, onerror=walk_error):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        paths.extend(Path(current) / n for n in sorted(names))
    print(f'Discovered {len(paths)} files', flush=True)
    def process(path):
        relative = path.relative_to(root).as_posix()
        row = {'file_path': relative}
        try:
            if path.is_symlink():
                return {**row, 'bucket': 'review', 'category': 'symlink', 'summary_eligible': False, 'reason': 'Symlink not followed'}
            raw = path.read_bytes()
            row.update(classify(relative, raw, args.min_code_lines), source_bytes=len(raw), source_sha256=hashlib.sha256(raw).hexdigest())
            snapshot = args.output / 'source' / relative
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            snapshot.write_bytes(raw)
            target = args.output / 'categorized' / row['bucket'] / row['category'] / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            os.link(snapshot, target)
            row['categorized_path'] = str(target.relative_to(args.output))
        except Exception as exc:
            row.update(bucket='review', category='read_error', summary_eligible=False, reason=str(exc))
        return row
    rows = []
    with (args.output / 'inventory.jsonl').open('w') as inventory, ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(process, p) for p in paths]
        for i, future in enumerate(as_completed(futures), 1):
            row = future.result(); rows.append(row)
            inventory.write(json.dumps(row, ensure_ascii=False) + '\n'); inventory.flush()
            if i % 100 == 0 or i == len(paths): print(f'Classified {i}/{len(paths)}', flush=True)
    for bucket in ('eligible', 'excluded', 'review'):
        selected = sorted((r for r in rows if r['bucket'] == bucket), key=lambda r: r['file_path'])
        (args.output / f'{bucket}.jsonl').write_text(''.join(json.dumps(r, ensure_ascii=False)+'\n' for r in selected))
    report = {'source_root': str(root), 'total_files': len(paths), 'accounted_files': len(rows),
              'counts': dict(Counter(r['bucket'] for r in rows)),
              'categories': dict(Counter(r['bucket']+'/'+r['category'] for r in rows)),
              'minimum_significant_lines': args.min_code_lines,
              'note': 'Heuristic role categories, not semantic function clusters. Review files are preserved and not sent to K3 automatically.'}
    (args.output / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps(report, ensure_ascii=False), flush=True)
    if not rows or any(r['category'] == 'read_error' for r in rows):
        raise RuntimeError('Empty input or read errors; do not start summaries until resolved')

if __name__ == '__main__': main()
