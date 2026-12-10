#!/usr/bin/env python3
"""Verified local source mirror with bounded reads from the remote mount."""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading


class SourceUnavailable(RuntimeError):
    """A source could not be read and verified within the allotted time."""


SNAPSHOT_ROOT = Path(__file__).resolve().parents[2] / 'plans/slang/sample10/source_snapshots'


def _relative(file_path: str) -> Path:
    path = Path(file_path)
    if path.is_absolute() or not path.parts or '..' in path.parts:
        raise SourceUnavailable(f'invalid relative source path: {file_path}')
    return path


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_remote(path: Path, timeout: float) -> bytes:
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    process = subprocess.Popen(
        [sys.executable, '-c', 'import pathlib,sys;sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())', str(path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        data, errors = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        # FUSE requests can remain uninterruptible briefly. Never let wait()
        # turn a bounded read into an unbounded caller stall.
        try:
            process.communicate(timeout=1)
        except subprocess.TimeoutExpired:
            threading.Thread(target=process.communicate, daemon=True).start()
        raise SourceUnavailable(f'source read timed out after {timeout:g}s: {path}') from None
    if process.returncode:
        raise SourceUnavailable(f'source read failed for {path}: {errors.decode("utf-8", errors="replace")[-500:]}')
    return data


def ensure_cached(file_path, expected_sha, source_root, cache_root, timeout=45) -> Path:
    """Return a verified mirrored file, using reviewed sample snapshots first.

    Source hashes are exact bytes, matching the summary generator for valid UTF-8.
    Concurrent writers use distinct temporary files and atomic replacement.
    """
    relative = _relative(str(file_path))
    if not isinstance(expected_sha, str) or len(expected_sha) != 64 or any(c not in '0123456789abcdef' for c in expected_sha):
        raise SourceUnavailable(f'invalid expected SHA256 for {file_path}')
    cache_root = Path(cache_root).absolute()
    target = cache_root / relative
    if not target.resolve().is_relative_to(cache_root.resolve()):
        raise SourceUnavailable(f'cache path escapes cache root: {file_path}')
    if target.is_file():
        if _digest(target.read_bytes()) == expected_sha:
            return target
    snapshot = SNAPSHOT_ROOT / relative
    data = None
    if snapshot.is_file():
        candidate = snapshot.read_bytes()
        if _digest(candidate) == expected_sha:
            data = candidate
    if data is None:
        data = _read_remote(Path(source_root) / relative, float(timeout))
    actual = _digest(data)
    if actual != expected_sha:
        raise SourceUnavailable(f'source hash mismatch for {file_path}: expected {expected_sha}, got {actual}')
    try:
        data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise SourceUnavailable(f'source is not valid UTF-8: {file_path}') from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_name = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.source-', dir=target.parent, delete=False) as handle:
            temp_name = handle.name
            handle.write(data)
        os.replace(temp_name, target)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True, help='JSONL with file_path and source_sha256')
    parser.add_argument('--source-root', type=Path, required=True)
    parser.add_argument('--cache-root', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=8)
    parser.add_argument('--timeout', type=float, default=45)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.manifest.read_text().splitlines() if line.strip()]
    def prefetch(row):
        result = {'file_path': row['file_path'], 'source_sha256': row['source_sha256']}
        try:
            result['cached_path'] = str(ensure_cached(row['file_path'], row['source_sha256'], args.source_root, args.cache_root, args.timeout))
            result['status'] = 'verified'
        except (SourceUnavailable, OSError) as exc:
            result.update(status='unavailable', error=str(exc))
        return result
    args.report.parent.mkdir(parents=True, exist_ok=True)
    counts = {'verified': 0, 'unavailable': 0}
    with ThreadPoolExecutor(max_workers=args.workers) as pool, args.report.open('w') as handle:
        for result in pool.map(prefetch, rows):
            handle.write(json.dumps(result, ensure_ascii=False) + '\n')
            handle.flush()
            counts[result['status']] += 1
    print(json.dumps(counts))


if __name__ == '__main__':
    main()
