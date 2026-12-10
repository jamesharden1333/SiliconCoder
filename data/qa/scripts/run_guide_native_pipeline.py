#!/usr/bin/env python3
"""Run the graph-free User Guide to Blueprint and QA pipeline."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.guide_runtime import DEFAULT_SELF_HOSTED_API_ROOT  # noqa: E402

STAGES = ("essence", "prefilter", "plan", "blueprint", "qa", "compile")


def run(command: list[str], *, dry_run: bool) -> None:
    print(" ".join(command), flush=True)
    if not dry_run:
        subprocess.run(command, cwd=PROJECT_ROOT, check=True)


def review_arguments(args: argparse.Namespace, prefix: str) -> list[str]:
    values: list[str] = []
    if args.review_base_url:
        values.extend([f"--{prefix}-base-url", args.review_base_url])
    if args.review_model:
        values.extend([f"--{prefix}-model", args.review_model])
    if args.review_api_key_env:
        values.extend([f"--{prefix}-api-key-env", args.review_api_key_env])
    return values


def reached(current: str, stop_after: str) -> bool:
    return STAGES.index(current) >= STAGES.index(stop_after)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--software", required=True, choices=["verilator", "yosys", "ghdl", "klayout"])
    parser.add_argument("--chunks", type=Path)
    parser.add_argument("--essence", type=Path)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--api-root", default=DEFAULT_SELF_HOSTED_API_ROOT)
    parser.add_argument("--prefilter-model", default="Qwen/Qwen3.8-27B")
    parser.add_argument("--prefilter-api-key-env", default="QWEN_API_KEY")
    parser.add_argument("--generation-model", default="kimi-k3")
    parser.add_argument("--generation-api-key-env", default="K3_API_KEY")
    parser.add_argument("--review-base-url")
    parser.add_argument("--review-model")
    parser.add_argument("--review-api-key-env")
    parser.add_argument("--single", type=int, default=30)
    parser.add_argument("--composite", type=int, default=30)
    parser.add_argument("--context-window", type=int, default=2)
    parser.add_argument("--seed", type=int, default=20260901)
    parser.add_argument("--prefilter-concurrency", type=int, default=16)
    parser.add_argument("--generation-concurrency", type=int, default=6)
    parser.add_argument("--validate-workers", type=int, default=4)
    parser.add_argument("--max-code-repairs", type=int, default=3)
    parser.add_argument("--skip-compile", action="store_true")
    parser.add_argument("--refresh-essence", action="store_true")
    parser.add_argument("--stop-after", choices=STAGES, default="compile")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    chunks = args.chunks or PROJECT_ROOT / "dataset" / "user_guide_chunks" / f"{args.software}_guide_chunks.jsonl"
    essence = args.essence or PROJECT_ROOT / "dataset" / "user_guides" / f"essence_{args.software}.md"
    run_dir = args.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)

    if args.refresh_essence or not essence.is_file():
        run(
            [
                sys.executable,
                "scripts/generate_guide_essence.py",
                "--chunks",
                str(chunks),
                "--software",
                args.software,
                "--output",
                str(essence),
                "--work-dir",
                str(run_dir / "00_essence"),
                "--base-url",
                args.api_root,
                "--model",
                args.generation_model,
                "--api-key-env",
                args.generation_api_key_env,
                "--force",
            ],
            dry_run=args.dry_run,
        )
    if reached("essence", args.stop_after):
        return

    prefilter_dir = run_dir / "01_prefilter"
    run(
        [
            sys.executable,
            "scripts/prefilter_guide_chunks.py",
            "--chunks",
            str(chunks),
            "--essence",
            str(essence),
            "--base-url",
            args.api_root,
            "--model",
            args.prefilter_model,
            "--api-key-env",
            args.prefilter_api_key_env,
            "--concurrency",
            str(args.prefilter_concurrency),
            "--output-dir",
            str(prefilter_dir),
        ],
        dry_run=args.dry_run,
    )
    if reached("prefilter", args.stop_after):
        return

    plan_dir = run_dir / "02_plan"
    run(
        [
            sys.executable,
            "scripts/plan_guide_blueprint_jobs.py",
            "--kept-chunks",
            str(prefilter_dir / "kept_chunks.jsonl"),
            "--all-chunks",
            str(chunks),
            "--software",
            args.software,
            "--single",
            str(args.single),
            "--composite",
            str(args.composite),
            "--context-window",
            str(args.context_window),
            "--seed",
            str(args.seed),
            "--output-dir",
            str(plan_dir),
        ],
        dry_run=args.dry_run,
    )
    if reached("plan", args.stop_after):
        return

    blueprint_dir = run_dir / "03_blueprints"
    blueprint_command = [
        sys.executable,
        "scripts/run_guide_blueprint_gen.py",
        "--jobs",
        str(plan_dir / "jobs.jsonl"),
        "--chunks",
        str(chunks),
        "--essence",
        str(essence),
        "--base-url",
        args.api_root,
        "--model",
        args.generation_model,
        "--api-key-env",
        args.generation_api_key_env,
        "--concurrency",
        str(args.generation_concurrency),
        "--output-dir",
        str(blueprint_dir),
        "--resume",
    ]
    blueprint_command.extend(review_arguments(args, "critic"))
    run(blueprint_command, dry_run=args.dry_run)
    if reached("blueprint", args.stop_after):
        return

    qa_dir = run_dir / "04_qa"
    qa_command = [
        sys.executable,
        "scripts/run_guide_qa_gen.py",
        "--blueprints",
        str(blueprint_dir / "accepted_blueprints.jsonl"),
        "--chunks",
        str(chunks),
        "--essence",
        str(essence),
        "--base-url",
        args.api_root,
        "--model",
        args.generation_model,
        "--api-key-env",
        args.generation_api_key_env,
        "--concurrency",
        str(args.generation_concurrency),
        "--output-dir",
        str(qa_dir),
    ]
    qa_command.extend(review_arguments(args, "review"))
    run(qa_command, dry_run=args.dry_run)
    if reached("qa", args.stop_after):
        return

    if not args.skip_compile:
        compile_dir = run_dir / "05_compile"
        run(
            [
                sys.executable,
                "scripts/run_guide_compile_loop.py",
                "--input-jsonl",
                str(qa_dir / "question_pass.jsonl"),
                "--output-dir",
                str(compile_dir),
                "--base-url",
                args.api_root,
                "--model",
                args.generation_model,
                "--api-key-env",
                args.generation_api_key_env,
                "--validate-workers",
                str(args.validate_workers),
                "--max-code-repairs",
                str(args.max_code_repairs),
            ],
            dry_run=args.dry_run,
        )

    manifest = {
        "schema": "zhiman.guide-native-pipeline/v1",
        "software": args.software,
        "chunks": str(chunks),
        "essence": str(essence),
        "prefilter_model": args.prefilter_model,
        "generation_model": args.generation_model,
        "review_model": args.review_model or args.generation_model,
        "knowledge_graph_runtime_dependency": False,
    }
    (run_dir / "pipeline_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
