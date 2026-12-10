"""Collect public candidate repositories without running any upstream code."""
import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def save(path, value):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    tmp.replace(path)


PATTERN = re.compile(
    r'cvdp[_ -]?benchmark|verilog[_ -]?eval|\brtllm\b|archxbench|picbench|'
    r'netlistbench|vhdlbench|vhdlsuite|notsotiny|rule2drc|pyhdl[_ -]?eval|'
    r'creativeval|chipbench|hdlbits|analoggenie|align-analoglayout|'
    r'scale-lab/pluto|tiny[_ -]?tapeout|tinytapeout', re.I)
TEXT_EXTS = {'.py', '.v', '.sv', '.vh', '.svh', '.vhd', '.vhdl', '.sp', '.spice',
             '.cir', '.ckt', '.scs', '.cdl', '.lib', '.drc', '.lydrc', '.rb',
             '.sch', '.sym', '.md', '.txt', '.rst', '.json', '.yml', '.yaml',
             '.toml', '.tcl', '.sby', '.core', '.f', '.sh', '.xml', '.lym'}


def run_git(args, cwd=None, timeout=90):
    return subprocess.check_output(['git', '-c', 'core.hooksPath=/dev/null', *args],
                                   cwd=cwd, env=ENV, timeout=timeout, stderr=subprocess.PIPE)


def collect(spec):
    repo = spec['repo']
    key = repo.replace('/', '__')
    dest = ROOT / 'repos' / key
    row = dict(spec, started_at=now(), local_path=str(dest),
               status='collecting', training_eligible=False,
               decontamination='pending_frozen_benchmark_manifest_comparison',
               functional_validation='not_run')
    print(json.dumps({'event': 'start', 'repo': repo}), flush=True)
    try:
        if not dest.exists():
            staging = ROOT / 'repos' / (key + '.partial')
            if staging.exists():
                raise RuntimeError('Partial checkout exists; inspect before retry: ' + str(staging))
            with (ROOT / 'logs' / (key + '.clone.log')).open('w') as log:
                subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--depth=1',
                                '--no-tags', spec['url'], str(staging)], env=ENV,
                               stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1200)
            staging.rename(dest)
        origin = run_git(['remote', 'get-url', 'origin'], dest).decode().strip()
        if origin != spec['url']:
            raise RuntimeError('Existing origin differs from requested source')
        row['origin'] = origin
        row['commit'] = run_git(['rev-parse', 'HEAD'], dest).decode().strip()
        row['tree'] = run_git(['rev-parse', 'HEAD^{tree}'], dest).decode().strip()
        row['commit_time'] = run_git(['show', '-s', '--format=%cI', 'HEAD'], dest).decode().strip()
        row['shallow'] = run_git(['rev-parse', '--is-shallow-repository'], dest).decode().strip() == 'true'
        row['clean_checkout'] = not run_git(['status', '--porcelain', '--untracked-files=no'], dest).strip()
        tracked = run_git(['ls-files', '--stage', '-z'], dest)
        counts = {'tracked_files': 0, 'tracked_bytes': 0, 'focus_files': 0,
                  'symlinks': 0, 'missing_files': 0, 'submodules_unfetched': 0,
                  'lfs_pointers_unfetched': 0, 'benchmark_reference_flags': 0}
        extensions = {}
        licenses, submodules, pointers, flags = [], [], [], []
        inventory = ROOT / 'inventory' / (key + '.files.jsonl')
        digest = hashlib.sha256()
        with inventory.open('wb') as out:
            for entry in tracked.split(b'\0'):
                if not entry:
                    continue
                metadata, pathbytes = entry.split(b'\t', 1)
                mode, blob, stage = metadata.decode().split()
                rel = os.fsdecode(pathbytes)
                item = {'path': rel, 'git_mode': mode, 'git_object': blob,
                        'training_eligible': False}
                if mode == '160000':
                    submodules.append({'path': rel, 'commit': blob})
                    counts['submodules_unfetched'] += 1
                    item['kind'] = 'unfetched_submodule'
                else:
                    counts['tracked_files'] += 1
                    file = dest / rel
                    ext = file.suffix.lower()
                    extensions[ext] = extensions.get(ext, 0) + 1
                    item['focus_path'] = any(rel.startswith(p) for p in spec['focus_paths'])
                    counts['focus_files'] += int(item['focus_path'])
                    try:
                        info = file.lstat()
                        item['bytes'] = info.st_size
                        counts['tracked_bytes'] += info.st_size
                        item['kind'] = 'symlink' if stat.S_ISLNK(info.st_mode) else 'file'
                        if item['kind'] == 'symlink':
                            counts['symlinks'] += 1
                            item['link_target'] = os.readlink(file)
                        elif stat.S_ISREG(info.st_mode):
                            if re.match(r'^(license|licence|copying|notice)([._-]|$)', file.name, re.I):
                                licenses.append(rel)
                            matches = set(PATTERN.findall(rel))
                            if info.st_size <= 2 * 1024 * 1024:
                                raw = file.read_bytes()
                                item['sha256'] = hashlib.sha256(raw).hexdigest()
                                if raw.startswith(b'version https://git-lfs.github.com/spec/v1'):
                                    pointers.append(rel)
                                    counts['lfs_pointers_unfetched'] += 1
                                if ext in TEXT_EXTS or file.name.lower().startswith('readme'):
                                    matches.update(PATTERN.findall(raw.decode('utf-8', errors='replace')))
                            else:
                                item['sha256_status'] = 'large_file_git_blob_id_recorded'
                            if matches:
                                item['benchmark_reference_flags'] = sorted(matches)
                                flags.append({'path': rel, 'matched_terms': sorted(matches),
                                              'decision': 'hold_for_review_not_proof_of_contamination'})
                                counts['benchmark_reference_flags'] += 1
                    except FileNotFoundError:
                        counts['missing_files'] += 1
                        item['kind'] = 'missing'
                data = (json.dumps(item, ensure_ascii=False) + '\n').encode()
                out.write(data)
                digest.update(data)
        row.update(counts)
        row['extensions'] = dict(sorted(extensions.items(), key=lambda x: -x[1]))
        row['license_files'] = licenses
        row['submodules'] = submodules
        row['lfs_pointer_paths'] = pointers
        row['inventory'] = str(inventory)
        row['inventory_sha256'] = digest.hexdigest()
        row['focus_paths_present'] = {p: (dest / p).exists() for p in spec['focus_paths']}
        row['gitmodules_text'] = (dest / '.gitmodules').read_text() if (dest / '.gitmodules').is_file() else None
        save(ROOT / 'inventory' / (key + '.review_flags.json'), flags)
        row['status'] = 'collected_candidate' if row['clean_checkout'] and not counts['missing_files'] else 'incomplete_checkout'
    except Exception as exc:
        row['status'] = 'failed'
        row['error'] = type(exc).__name__ + ': ' + str(exc)
    row['finished_at'] = now()
    save(ROOT / 'manifests' / (key + '.json'), row)
    print(json.dumps({'event': 'finish', 'repo': repo, 'status': row['status'],
                      'files': row.get('tracked_files'), 'error': row.get('error')}), flush=True)
    return row


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    ROOT = args.root.resolve()
    os.umask(0o022)
    for folder in ['repos', 'logs', 'inventory', 'manifests']:
        (ROOT / folder).mkdir(parents=True, exist_ok=True)
    ENV = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_LFS_SKIP_SMUDGE='1')
    config = json.loads(args.config.read_text())
    for spec in config['repos']:
        assert spec['url'] == 'https://github.com/' + spec['repo'] + '.git'
        assert not PATTERN.search(spec['repo']), 'Evaluation-related repository blocked'
    started = now()
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(collect, spec) for spec in config['repos']]
        for future in concurrent.futures.as_completed(futures):
            rows.append(future.result())
            save(ROOT / 'progress.json', {'started_at': started, 'updated_at': now(),
                 'total': len(config['repos']), 'finished': len(rows),
                 'repos': sorted(rows, key=lambda r: r['repo'])})
    summary = {'started_at': started, 'finished_at': now(), 'total': len(rows),
               'collected': sum(r['status'] == 'collected_candidate' for r in rows),
               'failed': sum(r['status'] == 'failed' for r in rows),
               'training_eligible_samples': 0,
               'repos': sorted(rows, key=lambda r: r['repo']),
               'limitations': config['limitations']}
    save(ROOT / 'collection_manifest.json', summary)
    print(json.dumps({'event': 'complete', 'collected': summary['collected'], 'total': len(rows)}), flush=True)
