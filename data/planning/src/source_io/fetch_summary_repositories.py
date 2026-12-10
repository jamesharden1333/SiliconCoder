#!/usr/bin/env python3
"""Fetch every GitHub repository referenced by an address-summary Markdown file."""
from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time


ADDRESS = re.compile(r"\*\*地址：\*\* `([^`]+)`")


def repository_url(directory: str) -> str:
    if "__" not in directory:
        raise ValueError(f"repository directory lacks owner separator: {directory}")
    owner, repository = directory.split("__", 1)
    return f"https://github.com/{owner}/{repository}.git"


def fetch(directory: str, root: Path, retries: int) -> dict:
    target = root / directory
    url = repository_url(directory)
    if (target / ".git").is_dir():
        commit = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "HEAD"],
            check=True, text=True, capture_output=True,
        ).stdout.strip()
        return {"repository": directory, "url": url, "status": "existing", "commit": commit}
    error = ""
    for attempt in range(1, retries + 2):
        with tempfile.TemporaryDirectory(prefix=f".{directory}-", dir=root) as temp:
            checkout = Path(temp) / directory
            command = [
                "git", "clone", "--depth", "1", "--filter=blob:none", "--no-tags",
                url, str(checkout),
            ]
            completed = subprocess.run(command, text=True, capture_output=True)
            if completed.returncode == 0:
                commit = subprocess.run(
                    ["git", "-C", str(checkout), "rev-parse", "HEAD"],
                    check=True, text=True, capture_output=True,
                ).stdout.strip()
                checkout.replace(target)
                return {
                    "repository": directory, "url": url, "status": "fetched",
                    "commit": commit, "attempt": attempt,
                }
            error = (completed.stderr or completed.stdout)[-1000:]
        time.sleep(min(15, attempt * 3))
    return {"repository": directory, "url": url, "status": "failed", "error": error}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summaries", type=Path, required=True)
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--retries", type=int, default=2)
    args = parser.parse_args()
    if args.workers < 1 or args.retries < 0:
        parser.error("workers must be positive and retries nonnegative")
    paths = ADDRESS.findall(args.summaries.read_text(encoding="utf-8"))
    repositories = sorted({path.split("/", 1)[0] for path in paths})
    args.source_root.mkdir(parents=True, exist_ok=True)
    results = []
    with ThreadPoolExecutor(max_workers=min(args.workers, len(repositories))) as pool:
        futures = {pool.submit(fetch, repo, args.source_root, args.retries): repo for repo in repositories}
        for future in as_completed(futures):
            result = future.result()
            results.append(result)
            print(json.dumps(result, ensure_ascii=False), flush=True)
    results.sort(key=lambda row: row["repository"])
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open("w", encoding="utf-8") as handle:
        for result in results:
            handle.write(json.dumps(result, ensure_ascii=False) + "\n")
    counts = {status: sum(row["status"] == status for row in results) for status in ("existing", "fetched", "failed")}
    print(json.dumps({"repositories": len(results), "counts": counts, "report": str(args.report)}))


if __name__ == "__main__":
    main()
