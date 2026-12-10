"""Thin command facade for coding-repo generation and streaming review."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGETS = {
    "native": ROOT / "scripts" / "run_guide_native_pipeline.py",
    "stream-verify": ROOT / "scripts" / "watch_generated_parts_verify.py",
    "review": ROOT / "coding_repo" / "review_engine" / "run.py",
}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] in {"-h", "--help"}:
        print("usage: run_coding_repo.py {native|stream-verify|review} [target options]")
        raise SystemExit(0)
    command = sys.argv[1]
    if command not in TARGETS:
        raise SystemExit(f"unknown command: {command}")
    raise SystemExit(subprocess.call([sys.executable, str(TARGETS[command]), *sys.argv[2:]], cwd=ROOT))


if __name__ == "__main__":
    main()
