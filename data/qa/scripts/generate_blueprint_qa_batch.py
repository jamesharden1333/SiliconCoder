#!/usr/bin/env python3
"""Generate Question and Answer together from Task Blueprints only."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from clients.chunk_store import load_index
from generator.blueprint_qa import (
    build_blueprint_qa_prompt,
    infer_blueprint_identity,
    stable_split,
    validate_blueprint_qa_response,
    validate_task_blueprint,
)
from scripts.qa_runtime import load_api_key_pool, openai_json_call, write_json, write_jsonl
from version import POLICY_VERSION as BASE_POLICY_VERSION


POLICY_VERSION = f"{BASE_POLICY_VERSION}_task_blueprint_qa_v2"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blueprints-jsonl", type=Path, required=True)
    parser.add_argument("--skills-jsonl", type=Path, required=True)
    parser.add_argument(
        "--validation-catalog",
        type=Path,
        default=PROJECT_ROOT / "configs" / "blueprint_validation_catalog.json",
    )
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--max-tokens", type=int, default=16_384)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--task-id", action="append", dest="task_ids")
    args = parser.parse_args()
    for field in ("workers", "attempts", "max_tokens"):
        if getattr(args, field) < 1:
            parser.error(f"--{field.replace('_', '-')} must be positive")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    return args


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    output = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{path}:{line_number}: expected object")
            output.append(value)
    return output


def load_catalog(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    value = read_json(path)
    profiles = value.get("software_profiles") if isinstance(value, dict) else None
    if not isinstance(profiles, list):
        raise ValueError("validation catalog needs software_profiles array")
    output: dict[str, dict[str, Any]] = {}
    for profile in profiles:
        if not isinstance(profile, dict) or not profile.get("software"):
            continue
        names = [str(profile["software"]), *[str(item) for item in profile.get("aliases") or []]]
        for name in names:
            output[name.casefold()] = profile
    return output


def sample_id(task_id: str) -> str:
    return "-".join(part for part in task_id.replace("_", "-").split("-") if part).lower() + "-qa"


def _call_qa(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    prompt: str,
    blueprint: dict[str, Any],
    software: str,
    language: str,
    sample_dir: Path,
) -> dict[str, Any]:
    last_error = ""
    for attempt in range(1, args.attempts + 1):
        attempt_prompt = prompt
        if last_error:
            attempt_prompt += (
                "\n\n上一轮输出未通过格式校验："
                + last_error
                + "。请只根据同一 Task Blueprint 重新输出完整 QA JSON。"
            )
        try:
            parsed, raw = openai_json_call(
                api_key=api_keys,
                base_url=args.base_url,
                model=args.model,
                system_prompt=(
                    "你是 Coding SFT QA 生成器。Task Blueprint 是唯一输入规范。一次生成"
                    "Question 与 Answer，禁止检索或引用 source chunks，禁止输出 thinking、"
                    "思维链、证据或草稿，并返回合法 JSON。"
                ),
                user_prompt=attempt_prompt,
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                temperature=0.1,
            )
            write_json(
                sample_dir / f"12_qa_response_attempt{attempt}.json",
                {"parsed": parsed, "raw_api_response": raw},
            )
            return validate_blueprint_qa_response(
                parsed,
                blueprint=blueprint,
                language=language,
                software=software,
            )
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            write_json(
                sample_dir / f"12_qa_error_attempt{attempt}.json",
                {"error": last_error, "traceback": traceback.format_exc()},
            )
            if attempt < args.attempts:
                time.sleep(min(2 ** (attempt - 1), 8))
    raise RuntimeError(f"Blueprint QA generation failed: {last_error}")


def process_one(
    *,
    args: argparse.Namespace,
    api_keys: Any,
    rank: int,
    raw_blueprint: dict[str, Any],
    skills: dict[str, dict[str, Any]],
    catalog: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    sample_dir = args.run_dir / "samples" / f"{rank:04d}"
    sample_dir.mkdir(parents=True, exist_ok=True)
    final_path = sample_dir / "13_final_qa.json"
    skip_path = sample_dir / "13_generation_skip.json"
    if final_path.is_file():
        return {"sample_rank": rank, "status": "generated", "resumed": True}
    if skip_path.is_file():
        return {"sample_rank": rank, "status": "skipped", "resumed": True}
    try:
        blueprint = validate_task_blueprint(raw_blueprint)
        selected_skills = [skills.get(str(node_id)) or {} for node_id in blueprint["node_ids"]]
        if any(not item for item in selected_skills):
            missing = [
                node_id
                for node_id, item in zip(blueprint["node_ids"], selected_skills)
                if not item
            ]
            raise ValueError(f"Blueprint references missing Skill Cards: {missing}")
        software, version, language, node_path = infer_blueprint_identity(blueprint, skills)
        validation_profile = catalog.get(software.casefold()) or {}
        prompt = build_blueprint_qa_prompt(
            blueprint=blueprint,
            software=software,
            version=version,
            language=language,
        )
        (sample_dir / "11_qa_prompt.txt").write_text(prompt, encoding="utf-8")
        write_json(
            sample_dir / "00_blueprint_manifest.json",
            {
                "policy_version": POLICY_VERSION,
                "task_id": blueprint["task_id"],
                "source_blueprints": str(args.blueprints_jsonl.resolve()),
                "model": args.model,
                "qa_model_input": ["task_blueprint", "software", "version", "language", "project_contract"],
                "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
                "project_contract_source": "configs/blueprint_project_contracts.json or blueprint.project_contract",
                "raw_source_chunks_visible_to_qa_model": False,
                "skill_cards_visible_to_qa_model": False,
                "validation_profile_visible_to_qa_model": False,
                "question_answer_generated_together": True,
                "thinking_enabled": False,
            },
        )
        qa = _call_qa(
            args=args,
            api_keys=api_keys,
            prompt=prompt,
            blueprint=blueprint,
            software=software,
            language=language,
            sample_dir=sample_dir,
        )
        if qa["generation_status"] == "skip":
            skipped = {
                "sample_rank": rank,
                "policy_version": POLICY_VERSION,
                "task_blueprint": blueprint,
                "generation_status": "skip",
                "skip_reason": qa["skip_reason"],
                "skip_detail": qa["skip_detail"],
            }
            write_json(skip_path, skipped)
            return {"sample_rank": rank, "status": "skipped", "resumed": False}
        result = {
            "schema_version": "blueprint-qa-v1",
            "sample_rank": rank,
            "sample_id": sample_id(blueprint["task_id"]),
            "task_id": blueprint["task_id"],
            "model": args.model,
            "policy_version": POLICY_VERSION,
            "software": software,
            "version": version,
            "split": stable_split(blueprint["task_id"]),
            "node_ids": list(blueprint["node_ids"]),
            "knowledge_path": node_path or [software, blueprint["node_ids"][0]],
            "task_blueprint": blueprint,
            "validation_profile": validation_profile,
            "source_chunk_ids": list(blueprint["source_chunks"]),
            "qa": qa,
            "status": "generated_unverified",
            "question_answer_generated_together": True,
            "thinking_enabled": False,
        }
        write_json(final_path, result)
        return {"sample_rank": rank, "status": "generated", "resumed": False}
    except Exception as exc:
        error = {
            "sample_rank": rank,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
        write_json(sample_dir / "error.json", error)
        return error


def _sft_projection(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "sample_id": record["sample_id"],
        "task_id": record["task_id"],
        "status": record["status"],
        "messages": [
            {"role": "user", "content": record["qa"]["question"]},
            {"role": "assistant", "content": record["qa"]["answer"]},
        ],
        "metadata": {
            "software": record["software"],
            "version": record["version"],
            "node_ids": record["node_ids"],
            "task_type": record["task_blueprint"]["task_type"],
            "difficulty": record["task_blueprint"]["difficulty"],
            "source_chunk_ids": record["source_chunk_ids"],
        },
    }


def rebuild_outputs(run_dir: Path) -> dict[str, Any]:
    generated = []
    skipped = []
    errors = []
    for sample_dir in sorted(
        (path for path in (run_dir / "samples").glob("*") if path.name.isdigit()),
        key=lambda path: int(path.name),
    ):
        if (sample_dir / "13_final_qa.json").is_file():
            generated.append(read_json(sample_dir / "13_final_qa.json"))
        elif (sample_dir / "13_generation_skip.json").is_file():
            skipped.append(read_json(sample_dir / "13_generation_skip.json"))
        elif (sample_dir / "error.json").is_file():
            errors.append(read_json(sample_dir / "error.json"))
    write_jsonl(run_dir / "blueprint_qa_generated.jsonl", generated)
    write_jsonl(run_dir / "sft_candidates_unverified.jsonl", [_sft_projection(item) for item in generated])
    write_jsonl(run_dir / "generation_skipped.jsonl", skipped)
    write_jsonl(run_dir / "errors.jsonl", errors)
    summary = {
        "policy_version": POLICY_VERSION,
        "processed": len(generated) + len(skipped) + len(errors),
        "generated": len(generated),
        "skipped": len(skipped),
        "errors": len(errors),
        "qa_generation_source": "task_blueprint_only",
        "raw_source_chunks_visible_to_qa_model": False,
        "question_answer_generated_together": True,
        "thinking_enabled": False,
    }
    write_json(run_dir / "summary.json", summary)
    return summary


def main() -> None:
    args = parse_args()
    args.run_dir.mkdir(parents=True, exist_ok=True)
    try:
        api_keys = load_api_key_pool(args.api_key_env)
    except ValueError as exc:
        raise SystemExit(f"Missing API key environment variable: {args.api_key_env}") from exc
    raw_blueprints = read_jsonl(args.blueprints_jsonl)
    if args.task_ids:
        selected = set(args.task_ids)
        raw_blueprints = [
            item
            for item in raw_blueprints
            if str(item.get("task_id") or (item.get("blueprint") or {}).get("task_id"))
            in selected
        ]
    if args.limit is not None:
        raw_blueprints = raw_blueprints[: args.limit]
    if not raw_blueprints:
        raise ValueError("no Task Blueprints selected")
    skills = load_index(args.skills_jsonl, "node_id")
    catalog = load_catalog(args.validation_catalog)
    futures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for rank, blueprint in enumerate(raw_blueprints, start=1):
            futures.append(
                pool.submit(
                    process_one,
                    args=args,
                    api_keys=api_keys,
                    rank=rank,
                    raw_blueprint=blueprint,
                    skills=skills,
                    catalog=catalog,
                )
            )
        for future in concurrent.futures.as_completed(futures):
            print(json.dumps(future.result(), ensure_ascii=False), flush=True)
    print(json.dumps(rebuild_outputs(args.run_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
