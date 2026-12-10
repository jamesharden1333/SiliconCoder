"""Verify collected snapshots and indices; never execute repository code."""
import concurrent.futures
import datetime
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

root = Path(sys.argv[1]).resolve()
manifest = json.loads((root / 'collection_manifest.json').read_text())


def check(row):
    repo = Path(row['local_path'])
    def git(*args):
        return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', *args],
                                       cwd=repo, stderr=subprocess.STDOUT, timeout=180).decode().strip()
    result = {'repo': row['repo']}
    try:
        result['head_matches'] = git('rev-parse', 'HEAD') == row['commit']
        result['tree_matches'] = git('rev-parse', 'HEAD^{tree}') == row['tree']
        result['clean_checkout'] = not git('status', '--porcelain', '--untracked-files=no')
        result['inventory_hash_matches'] = hashlib.sha256(Path(row['inventory']).read_bytes()).hexdigest() == row['inventory_sha256']
        git('fsck', '--connectivity-only', '--no-dangling')
        result['git_connectivity_ok'] = True
        result['passed'] = all(result[k] for k in ['head_matches', 'tree_matches', 'clean_checkout',
                                                  'inventory_hash_matches', 'git_connectivity_ok'])
    except Exception as exc:
        result['passed'] = False
        result['error'] = str(exc)
    return result


with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    checks = list(pool.map(check, manifest['repos']))
permissions = []
checked = 0
for path, dirs, files in os.walk(root, followlinks=False):
    for name in [''] + files:
        p = Path(path) / name
        mode = p.lstat().st_mode
        if stat.S_ISLNK(mode):
            continue
        needed = 0o005 if stat.S_ISDIR(mode) else 0o004
        checked += 1
        if mode & needed != needed:
            permissions.append(str(p))
parents = {str(p): bool(p.stat().st_mode & 0o001) for p in root.parents}
result = {'verified_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
          'repos': checks, 'all_repos_verified': all(x['passed'] for x in checks),
          'permission_entries_checked': checked, 'other_user_access_mode_issues': permissions,
          'parent_directories_other_traversable': parents,
          'permission_scope': 'POSIX other-mode bits of regular files/directories; symlink targets, ACLs and external mount policy are not asserted',
          'total_repos': len(checks),
          'tracked_files': sum(r['tracked_files'] for r in manifest['repos']),
          'tracked_bytes': sum(r['tracked_bytes'] for r in manifest['repos']),
          'unfetched_submodules': sum(r['submodules_unfetched'] for r in manifest['repos']),
          'unfetched_lfs_pointers': sum(r['lfs_pointers_unfetched'] for r in manifest['repos']),
          'reference_flagged_files': sum(r['benchmark_reference_flags'] for r in manifest['repos']),
          'training_eligible_samples': 0}
(root / 'verification.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n')
print(json.dumps({k: v for k, v in result.items() if k != 'repos'}, ensure_ascii=False, indent=2))
assert result['all_repos_verified'] and not permissions and all(parents.values())
