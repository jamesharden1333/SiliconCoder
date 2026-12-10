"""Attach at most two directly named dependencies as evidence, never build proof.

Resolution uses static include/use/context names and same-repository paths only.
No summary classification or semantic keyword routing is involved.
"""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path, PurePosixPath
import posixpath
import re

from batch_source_cache import SourceUnavailable, ensure_cached
from planner_common import source_packet

INVENTORY = Path(__file__).resolve().parents[2] / 'work/slang/batch5000/inventory.jsonl'

STANDARD_C_HEADERS = set('''assert.h complex.h ctype.h errno.h fenv.h float.h inttypes.h
iso646.h limits.h locale.h math.h setjmp.h signal.h stdalign.h stdarg.h
stdatomic.h stdbool.h stddef.h stdint.h stdio.h stdlib.h stdnoreturn.h
string.h tgmath.h threads.h time.h uchar.h wchar.h wctype.h'''.split())
STANDARD_CPP_HEADERS = set('''algorithm any array atomic bit bitset cassert cctype cerrno cfenv
cfloat charconv chrono cinttypes climits clocale cmath codecvt compare complex
concepts condition_variable coroutine csetjmp csignal cstdarg cstddef cstdint
cstdio cstdlib cstring ctgmath ctime cuchar cwchar cwctype deque exception
execution filesystem forward_list fstream functional future initializer_list
iomanip ios iosfwd iostream istream iterator latch limits list locale map memory
memory_resource mutex new numbers numeric optional ostream queue random ranges
ratio regex scoped_allocator set shared_mutex source_location span sstream stack
stacktrace stdexcept streambuf string string_view system_error thread tuple
type_traits typeindex typeinfo unordered_map unordered_set utility valarray variant
vector'''.split())


class SupportingPackets(list):
    """A normal packet list with nonfatal dependency diagnostics alongside it."""
    def __init__(self):
        super().__init__()
        self.missing_dependencies = []


@lru_cache(maxsize=2)
def _index(path=INVENTORY):
    by_name = defaultdict(list)
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        p = PurePosixPath(row['file_path'])
        by_name[(p.parts[0], p.name.casefold())].append(row)
    return by_name


def inventory_index(rows):
    """Build the dependency lookup from an in-memory source inventory."""
    by_name = defaultdict(list)
    for row in rows:
        path = PurePosixPath(row['file_path'])
        if not path.parts:
            continue
        by_name[(path.parts[0], path.name.casefold())].append(row)
    return by_name


def direct_references(seed_text, suffix):
    """Yield literal references in source order, ignoring C/SV block comments."""
    if suffix.lower() in ('.vhd', '.vhdl'):
        text = re.sub(r'--[^\n]*', '', seed_text)
        for match in re.finditer(r'^[ \t]*(use|context)\s+([^;]+);', text, re.I | re.M):
            kind, names = match.groups()
            for name in names.split(','):
                parts = name.strip().split('.')
                minimum = 3 if kind.lower() == 'use' else 2
                if len(parts) >= minimum and all(re.fullmatch(r'[a-zA-Z]\w*', p) for p in parts):
                    yield {'kind': 'vhdl_' + kind.lower(), 'name': name.strip(), 'unit': parts[1], 'line':text.count('\n',0,match.start())+1}
    else:
        text = re.sub(r'/\*.*?\*/', lambda m:'\n'*m.group().count('\n'), seed_text, flags=re.S)
        for match in re.finditer(r'^[ \t]*(#\s*include|`include)\s*([<"])([^>"\n]+)[>"]', text, re.M):
            yield {'kind':'sv_include' if match.group(1).startswith('`') else 'c_include', 'name':match.group(3), 'quoted':match.group(2)=='"', 'line':text.count('\n',0,match.start())+1}


def is_environment_reference(reference):
    if reference['kind'] == 'c_include':
        return reference['name'] in STANDARD_C_HEADERS | STANDARD_CPP_HEADERS
    if reference['kind'].startswith('vhdl_'):
        library = reference['name'].split('.', 1)[0].casefold()
        return library in {'ieee', 'std'}
    return False


def _common_parent(a, b):
    score = 0
    for x, y in zip(a.parent.parts, b.parent.parts):
        if x != y: break
        score += 1
    return score


def resolve_reference(seed_file, reference, index=None):
    index = _index() if index is None else index
    seed = PurePosixPath(seed_file)
    repo = seed.parts[0]
    vhdl = reference['kind'].startswith('vhdl_')
    if vhdl:
        names = [reference['unit'] + extension for extension in ('.vhd', '.vhdl')]
    else:
        names = [PurePosixPath(reference['name']).name]
    candidates = [r for name in names for r in index.get((repo,name.casefold()),[]) if r['file_path'] != seed_file]
    ranked = []
    for row in candidates:
        candidate = PurePosixPath(row['file_path'])
        if not vhdl and candidate.name != names[0]:
            continue  # C and SV include names are case-sensitive.
        direct = not vhdl and reference.get('quoted') and str(candidate) == posixpath.normpath(str(seed.parent / reference['name']))
        suffix = not vhdl and str(candidate).endswith('/' + reference['name'])
        # An include with directories must match that suffix or the explicit
        # seed-relative path; basename alone would invent an include search path.
        if not vhdl and '/' in reference['name'] and not (direct or suffix):
            continue
        score = (int(direct),int(suffix),int(candidate.parent == seed.parent),_common_parent(seed,candidate))
        ranked.append((score,row))
    if not ranked:
        return None, 'no_matching_inventory_path'
    best = max(score for score,_ in ranked)
    winners = [row for score,row in ranked if score == best]
    if len(winners) != 1:
        return None, 'ambiguous_same_repository_paths'
    return winners[0], None


def supporting_packets(seed_metadata, seed_text, source_root, cache_root, limit=2, max_chars=8000, index=None):
    result = SupportingPackets()
    if limit < 0 or max_chars < 1:
        raise ValueError('limit must be nonnegative and max_chars positive')
    limit = min(limit,2)
    seen = set()
    seed_file = seed_metadata['file_path']
    for reference in direct_references(seed_text, PurePosixPath(seed_file).suffix):
        if is_environment_reference(reference):
            continue
        row, reason = resolve_reference(seed_file, reference, index=index)
        if row is None:
            result.missing_dependencies.append({**reference,'status':reason})
            continue
        if row['file_path'] in seen:
            continue
        seen.add(row['file_path'])
        if len(result) >= limit:
            if __import__('source_first_v4').enabled():
                result.missing_dependencies.append({**reference,'file_path':row['file_path'],'status':'not_provided_context_limit'})
            continue
        try:
            cached = ensure_cached(row['file_path'], row['source_sha256'],source_root,cache_root,timeout=15)
            if reference['kind'].startswith('vhdl_'):
                text = re.sub(r'--[^\n]*','',cached.read_text())
                unit = re.escape(reference['unit'])
                declaration = r'\b(?:package\s+(?:body\s+)?|context\s+)' + unit + r'\s+is\b'
                if not re.search(declaration,text,re.I):
                    raise SourceUnavailable('matching filename does not declare requested VHDL unit')
            packet = source_packet(Path(cache_root),row,max_chars)
            packet['dependency_reference'] = reference
            packet['evidence_role'] = 'direct_dependency_context_only_not_complete_build_environment'
            result.append(packet)
        except (SourceUnavailable,OSError,ValueError) as error:
            result.missing_dependencies.append({**reference,'file_path':row['file_path'],'status':'unavailable','reason':str(error)})
    return result
