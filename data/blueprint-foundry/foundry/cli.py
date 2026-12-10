"""Command line entry point.

``foundry mine`` is the L0 vertical slice: guide chunks in, evidence atoms plus
a coverage ledger out, with spans for the whole run.

The output directory is treated as write-once. A rerun into a directory that
already holds records is refused unless ``--resume`` is passed, because the one
failure mode that actually destroyed work in the previous pipeline was a rerun
that resumed a directory whose state had already gone terminal.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from foundry.agents.miner import INSTRUCTIONS as MINER_INSTRUCTIONS
from foundry.agents.miner import PROMPT_KEY as MINER_PROMPT_KEY
from foundry.agents.miner import ROLE as MINER_ROLE, build_miner_agent
from foundry.settings import DEFAULT_PROFILES, FoundrySettings
from foundry.stages.chunks import load_chunks
from foundry.stages.mine import run_mining
from foundry.telemetry import TelemetryConfig, setup_telemetry, shutdown_telemetry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="foundry", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    mine = sub.add_parser("mine", help="L0: mine guide chunks into evidence atoms")
    mine.add_argument("--chunks", required=True, type=Path, help="guide chunks JSONL from data-syn")
    mine.add_argument("--out", required=True, type=Path, help="run directory (new unless --resume)")
    mine.add_argument("--software", default=None, help="keep only this software")
    mine.add_argument("--page-include", default=None, help="regex a page must match")
    mine.add_argument(
        "--page-exclude",
        default=None,
        help="regex a page must not match, e.g. release notes / install pages",
    )
    mine.add_argument("--min-chars", type=int, default=0, help="drop chunks shorter than this")
    mine.add_argument("--limit", type=int, default=0, help="first N chunks after filtering")
    mine.add_argument("--concurrency", type=int, default=0, help="override the profile's value")
    mine.add_argument("--base-url", default=None, help="override FOUNDRY_BASE_URL")
    mine.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES)
    mine.add_argument(
        "--prompt-file",
        type=Path,
        default=None,
        help="instructions JSON; defaults to configs/prompts.json or $FOUNDRY_PROMPT_FILE",
    )
    mine.add_argument("--resume", action="store_true", help="reuse terminal records in --out")
    return parser


def _guard_output_dir(run_dir: Path, resume: bool) -> None:
    records = run_dir / "records"
    if not records.is_dir():
        return
    existing = sum(1 for _ in records.glob("*.json"))
    if existing and not resume:
        raise SystemExit(
            f"{run_dir} already holds {existing} records. Use a new --out for a fresh run, "
            "or pass --resume to continue this one."
        )


def cmd_mine(args: argparse.Namespace) -> int:
    settings = FoundrySettings.load(args.profiles, base_url=args.base_url, prompt_file=args.prompt_file)
    profile = settings.profile(MINER_ROLE)

    chunks = load_chunks(
        args.chunks,
        software=args.software,
        page_include=args.page_include,
        page_exclude=args.page_exclude,
        min_chars=args.min_chars,
    )
    if args.limit > 0:
        chunks = chunks[: args.limit]
    if not chunks:
        raise SystemExit("no chunks left after filtering; check --software / --page-* / --min-chars")

    run_dir: Path = args.out
    _guard_output_dir(run_dir, args.resume)
    run_dir.mkdir(parents=True, exist_ok=True)
    # Registered before the snapshot so the digest covers the text that will
    # actually run even when the prompt file omits this key.
    settings.register_default(MINER_PROMPT_KEY, MINER_INSTRUCTIONS)
    # The prompt is editable now, so hashing it is not enough: the text that
    # actually ran is snapshotted next to the records it produced.
    (run_dir / "prompts.json").write_text(
        json.dumps(
            {
                "schema": "zhiman.foundry-run-prompts/v1",
                "run_id": run_dir.name,
                "prompt_file": str(settings.prompt_file) if settings.prompt_file else None,
                "digest": settings.prompt_digest(),
                "prompts": settings.effective_prompts(),
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    # run_id is the directory name so that resuming keeps the ledger keyed to
    # the same run instead of minting a new identity on every continuation.
    run_id = run_dir.name

    setup_telemetry(TelemetryConfig.from_env(run_id=run_id, run_dir=run_dir))
    try:
        agent = build_miner_agent(settings)
        summary = asyncio.run(
            run_mining(
                agent,
                chunks,
                run_dir=run_dir,
                run_id=run_id,
                concurrency=args.concurrency or profile.concurrency,
                resume=args.resume,
                provenance={
                    "chunks_file": str(args.chunks),
                    "software": args.software or "",
                    "page_include": args.page_include or "",
                    "page_exclude": args.page_exclude or "",
                    "min_chars": args.min_chars,
                    "limit": args.limit,
                    # Endpoint host only — never the key, and never the full URL
                    # with embedded credentials.
                    "base_url": settings.base_url,
                    "model": profile.model,
                    "temperature": profile.temperature,
                    "thinking": profile.thinking,
                    # The prompt is editable, so every run records which version
                    # of it its numbers came from.
                    "prompt_file": str(settings.prompt_file) if settings.prompt_file else None,
                    "prompt_sha256": settings.prompt_digest()[MINER_PROMPT_KEY]["sha256"],
                },
            )
        )
    finally:
        shutdown_telemetry()

    print(
        json.dumps(
            {
                key: summary[key]
                for key in (
                    "chunks_total",
                    "chunk_statuses",
                    "atoms_total",
                    "atoms_per_mined_chunk",
                    "by_kind",
                    "by_verifiability",
                    "error_count",
                    "duration_seconds",
                    "chunks_per_minute",
                )
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"\nrun dir: {run_dir}")
    return 1 if summary["error_count"] and not summary["atoms_total"] else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "mine":
        return cmd_mine(args)
    raise SystemExit(f"unknown command {args.command!r}")


if __name__ == "__main__":
    sys.exit(main())
