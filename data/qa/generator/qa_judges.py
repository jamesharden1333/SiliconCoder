"""LLM judges for Blueprint QA: leakage, consistency, accuracy, difficulty.

These are content gates. They do not call validate.sh and do not read source
chunks. Official pipeline: leakage after generate; the rest after Code
Validation pass.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from generator.blueprint_qa import DIFFICULTIES, validate_task_blueprint

JUDGE_SCHEMA = "qa-judges-v1"
JUDGE_IDS = ("leakage", "qa_consistency", "qa_accuracy", "difficulty")
VERDICTS = {"pass", "fail"}
LEAK_KINDS = {"command", "option", "code_substring", "fill_in_blank", "other"}
WHEN_VALUES = {"after_generate", "after_code_validation"}


def _oracle(blueprint: dict[str, Any]) -> dict[str, Any]:
    blueprint = validate_task_blueprint(blueprint)
    return {
        "task_id": blueprint["task_id"],
        "task_type": blueprint["task_type"],
        "difficulty": blueprint["difficulty"],
        "node_ids": list(blueprint["node_ids"]),
        "scenario": blueprint["scenario"],
        "required_capabilities": blueprint["required_capabilities"],
        "required_commands": blueprint["required_commands"],
        "required_solution_elements": blueprint["required_solution_elements"],
        "forbidden_assumptions": blueprint["forbidden_assumptions"],
    }


def _qa_pair(record: dict[str, Any]) -> tuple[str, str]:
    qa = record.get("qa") if isinstance(record.get("qa"), dict) else {}
    question = str(qa.get("question") or "").strip()
    answer = str(qa.get("answer") or "").strip()
    if not question or not answer:
        raise ValueError("record needs qa.question and qa.answer")
    return question, answer


def load_qa_judges_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    value = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or value.get("schema_version") != JUDGE_SCHEMA:
        raise ValueError(
            f"unsupported schema_version in {config_path}: "
            f"{value.get('schema_version')!r}"
        )
    judges = value.get("judges")
    if not isinstance(judges, dict) or not judges:
        raise ValueError(f"{config_path} needs a non-empty judges object")
    sequence = value.get("sequence") or list(judges)
    if not isinstance(sequence, list) or not sequence:
        raise ValueError(f"{config_path} needs a sequence array")
    for judge_id in sequence:
        spec = judges.get(judge_id)
        if not isinstance(spec, dict):
            raise ValueError(f"judges.{judge_id} is missing")
        when = str(spec.get("when") or "")
        if when not in WHEN_VALUES:
            raise ValueError(
                f"judges.{judge_id}.when must be after_generate or after_code_validation"
            )
        if judge_id not in JUDGE_IDS:
            raise ValueError(f"unknown judge id {judge_id!r}")
    return value


def enabled_judges(
    config: dict[str, Any],
    *,
    when: str | None = None,
    only: list[str] | None = None,
) -> list[str]:
    selected = list(only) if only else list(config.get("sequence") or [])
    output = []
    for judge_id in selected:
        spec = (config.get("judges") or {}).get(judge_id) or {}
        if not spec.get("enabled", True):
            continue
        if when and str(spec.get("when") or "") != when:
            continue
        output.append(judge_id)
    unknown = [item for item in output if item not in JUDGE_IDS]
    if unknown:
        raise ValueError(f"unknown judges: {unknown}")
    return output


def build_leakage_prompt(record: dict[str, Any]) -> str:
    """Question must not hand the student the Answer to copy."""

    question, answer = _qa_pair(record)
    oracle = _oracle(record["task_blueprint"])
    return (
        "你是 Coding QA Leakage judge。只判断 Question 有没有把 Answer 直接写进题面，"
        "让学生复制即可交差。不要评价编译、不要评价答案对不对，不要读取 source chunks。\n\n"
        "判定 fail 的典型情况：\n"
        "1. 题面已经出现 Answer 中的命令、option、关键字或完整代码片段。\n"
        "2. 填空/补全题把答案骨架写在题里，例如命令已写出只留一处空白。\n"
        "3. 题面同义复述了 Answer 的核心解法，遮住 Answer 仍能直接写出同样命令。\n\n"
        "判定 pass：题面只给工程情境、输入、约束和交付物；具体命令与代码只在 Answer 里。"
        "允许出现软件名、对象名、补丁名等任务给定物，那不是泄漏。\n\n"
        "输出严格 JSON："
        '{"judge":"leakage","verdict":"pass|fail","question_leaks_answer":false,'
        '"summary":"...",'
        '"leak_spans":[{"kind":"command|option|code_substring|fill_in_blank|other",'
        '"question_span":"...","answer_span":"...","reason":"..."}]}。'
        "pass 时 leak_spans 必须是空数组，question_leaks_answer=false；"
        "fail 时 question_leaks_answer=true 且至少一条 leak_span。\n\n"
        "Task Blueprint（不含 source_chunks）：\n"
        + json.dumps(oracle, ensure_ascii=False, indent=2)
        + "\n\nQuestion：\n"
        + question
        + "\n\nAnswer：\n"
        + answer
    )


def validate_leakage(response: dict[str, Any]) -> dict[str, Any]:
    verdict = str(response.get("verdict") or "")
    if verdict not in VERDICTS:
        raise ValueError("leakage.verdict must be pass|fail")
    leaks = bool(response.get("question_leaks_answer"))
    if leaks != (verdict == "fail"):
        raise ValueError("question_leaks_answer must match verdict")
    spans = response.get("leak_spans")
    if not isinstance(spans, list):
        raise ValueError("leak_spans must be an array")
    if verdict == "pass" and spans:
        raise ValueError("pass leakage cannot include leak_spans")
    if verdict == "fail" and not spans:
        raise ValueError("fail leakage must include leak_spans")
    normalized = []
    for item in spans:
        if not isinstance(item, dict):
            raise ValueError("every leak_span must be an object")
        kind = str(item.get("kind") or "other")
        if kind not in LEAK_KINDS:
            raise ValueError(f"invalid leak kind: {kind!r}")
        quote = str(item.get("question_span") or "").strip()
        if not quote:
            raise ValueError("leak_span.question_span must be non-empty")
        normalized.append(
            {
                "kind": kind,
                "question_span": quote,
                "answer_span": str(item.get("answer_span") or ""),
                "reason": str(item.get("reason") or ""),
            }
        )
    return {
        "schema_version": "qa-judge-leakage-v1",
        "judge": "leakage",
        "verdict": verdict,
        "question_leaks_answer": leaks,
        "summary": str(response.get("summary") or ""),
        "leak_spans": normalized,
    }


def build_consistency_prompt(record: dict[str, Any]) -> str:
    question, answer = _qa_pair(record)
    oracle = _oracle(record["task_blueprint"])
    return (
        "你是 Coding QA Consistency judge。只判断 Question 提出的每一项要求是否都在 Answer 里交付。"
        "不要重判编译，不要读取 source chunks。\n\n"
        "例如 Question 同时要求 max delay 和 min delay，Answer 只有 max，则 fail。\n"
        "Blueprint 的 required_solution_elements / required_commands 用来帮助识别题面要求，"
        "但以 Question 字面要求为准。题面没要求的 Blueprint 项标 not_in_question。\n\n"
        "输出严格 JSON："
        '{"judge":"qa_consistency","verdict":"pass|fail","summary":"...",'
        '"requirement_checks":[{"requirement":"...","source":"question|blueprint",'
        '"verdict":"satisfied|missing|not_in_question","reason":"..."}],'
        '"missing_requirements":["..."]}。'
        "pass 时 missing_requirements 必须是空数组。\n\n"
        "Task Blueprint（不含 source_chunks）：\n"
        + json.dumps(oracle, ensure_ascii=False, indent=2)
        + "\n\nQuestion：\n"
        + question
        + "\n\nAnswer：\n"
        + answer
    )


def validate_consistency(response: dict[str, Any]) -> dict[str, Any]:
    verdict = str(response.get("verdict") or "")
    if verdict not in VERDICTS:
        raise ValueError("qa_consistency.verdict must be pass|fail")
    missing = response.get("missing_requirements")
    if not isinstance(missing, list):
        raise ValueError("missing_requirements must be an array")
    missing_text = [str(item).strip() for item in missing if str(item).strip()]
    checks = response.get("requirement_checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError("requirement_checks must be a non-empty array")
    normalized = []
    for item in checks:
        if not isinstance(item, dict):
            raise ValueError("every requirement_check must be an object")
        item_verdict = str(item.get("verdict") or "")
        if item_verdict not in {"satisfied", "missing", "not_in_question"}:
            raise ValueError(f"invalid requirement verdict: {item_verdict!r}")
        normalized.append(
            {
                "requirement": str(item.get("requirement") or ""),
                "source": str(item.get("source") or "question"),
                "verdict": item_verdict,
                "reason": str(item.get("reason") or ""),
            }
        )
    if verdict == "pass" and missing_text:
        raise ValueError("pass consistency cannot list missing_requirements")
    if verdict == "fail" and not missing_text:
        raise ValueError("fail consistency must list missing_requirements")
    return {
        "schema_version": "qa-judge-consistency-v1",
        "judge": "qa_consistency",
        "verdict": verdict,
        "summary": str(response.get("summary") or ""),
        "requirement_checks": normalized,
        "missing_requirements": missing_text,
    }


def build_accuracy_prompt(record: dict[str, Any]) -> str:
    question, answer = _qa_pair(record)
    oracle = _oracle(record["task_blueprint"])
    return (
        "你是 Coding QA Accuracy judge。Code Validation 若已通过，不要再给编译打分。"
        "本阶段判断 Answer 是否在技术上真正完成了 Question 的意图：数值、对象名、命令语义、"
        "文件角色是否正确，有没有用错 API、写错约束、漏掉关键步骤。"
        "不要读取 source chunks。Task Blueprint 是教师侧技术规范。\n\n"
        "输出严格 JSON："
        '{"judge":"qa_accuracy","verdict":"pass|fail","summary":"...",'
        '"mismatches":[{"claim":"...","reason":"..."}]}。'
        "pass 时 mismatches 必须是空数组。\n\n"
        "Task Blueprint（不含 source_chunks）：\n"
        + json.dumps(oracle, ensure_ascii=False, indent=2)
        + "\n\nQuestion：\n"
        + question
        + "\n\nAnswer：\n"
        + answer
    )


def validate_accuracy(response: dict[str, Any]) -> dict[str, Any]:
    verdict = str(response.get("verdict") or "")
    if verdict not in VERDICTS:
        raise ValueError("qa_accuracy.verdict must be pass|fail")
    mismatches = response.get("mismatches")
    if not isinstance(mismatches, list):
        raise ValueError("mismatches must be an array")
    normalized = []
    for item in mismatches:
        if not isinstance(item, dict):
            raise ValueError("every mismatch must be an object")
        claim = str(item.get("claim") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if not claim or not reason:
            raise ValueError("mismatch needs claim and reason")
        normalized.append({"claim": claim, "reason": reason})
    if verdict == "pass" and normalized:
        raise ValueError("pass accuracy cannot include mismatches")
    if verdict == "fail" and not normalized:
        raise ValueError("fail accuracy must include mismatches")
    return {
        "schema_version": "qa-judge-accuracy-v1",
        "judge": "qa_accuracy",
        "verdict": verdict,
        "summary": str(response.get("summary") or ""),
        "mismatches": normalized,
    }


def build_difficulty_prompt(record: dict[str, Any]) -> str:
    question, answer = _qa_pair(record)
    oracle = _oracle(record["task_blueprint"])
    return (
        "你是 Coding QA Difficulty judge。根据冻结的 Question（可参考 Answer 复杂度）重新判定"
        " D1–D4，不要因为 Blueprint 上已有难度就照抄。不要读取 source chunks。\n\n"
        "标尺：\n"
        "D1 单节点、单命令或单文件片段。\n"
        "D2 单节点、多参数或多处必须同时正确的字段。\n"
        "D3 2–3 个技能组合，或调试依赖。\n"
        "D4 3–5 个技能或完整 workflow。\n\n"
        "本 judge 默认不淘汰样本，只打标签。输出严格 JSON："
        '{"judge":"difficulty","verdict":"pass","judged_difficulty":"D1|D2|D3|D4",'
        '"blueprint_difficulty":"D1|D2|D3|D4","agrees_with_blueprint":true,'
        '"summary":"...","reasons":["..."]}。\n\n'
        "Task Blueprint（不含 source_chunks）：\n"
        + json.dumps(oracle, ensure_ascii=False, indent=2)
        + "\n\nQuestion：\n"
        + question
        + "\n\nAnswer：\n"
        + answer
    )


def validate_difficulty(response: dict[str, Any]) -> dict[str, Any]:
    judged = str(response.get("judged_difficulty") or "")
    if judged not in DIFFICULTIES:
        raise ValueError("judged_difficulty must be D1|D2|D3|D4")
    blueprint_difficulty = str(response.get("blueprint_difficulty") or "")
    if blueprint_difficulty and blueprint_difficulty not in DIFFICULTIES:
        raise ValueError("blueprint_difficulty must be D1|D2|D3|D4")
    reasons = response.get("reasons")
    if not isinstance(reasons, list) or not reasons:
        raise ValueError("reasons must be a non-empty array")
    agrees = bool(response.get("agrees_with_blueprint"))
    if blueprint_difficulty:
        expected = judged == blueprint_difficulty
        if agrees != expected:
            raise ValueError("agrees_with_blueprint does not match difficulties")
    return {
        "schema_version": "qa-judge-difficulty-v1",
        "judge": "difficulty",
        "verdict": "pass",
        "judged_difficulty": judged,
        "blueprint_difficulty": blueprint_difficulty,
        "agrees_with_blueprint": agrees,
        "summary": str(response.get("summary") or ""),
        "reasons": [str(item) for item in reasons],
    }


PROMPTS: dict[str, Callable[[dict[str, Any]], str]] = {
    "leakage": build_leakage_prompt,
    "qa_consistency": build_consistency_prompt,
    "qa_accuracy": build_accuracy_prompt,
    "difficulty": build_difficulty_prompt,
}

VALIDATORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "leakage": validate_leakage,
    "qa_consistency": validate_consistency,
    "qa_accuracy": validate_accuracy,
    "difficulty": validate_difficulty,
}

SYSTEM_PROMPTS = {
    "leakage": (
        "你是 Coding QA Leakage judge。只判断题面是否直接泄露答案。"
        "不评价编译，不读取 source chunks，返回合法 JSON。"
    ),
    "qa_consistency": (
        "你是 Coding QA Consistency judge。判断 Question 的每项要求是否都在 Answer 中交付。"
        "不重判编译，不读取 source chunks，返回合法 JSON。"
    ),
    "qa_accuracy": (
        "你是 Coding QA Accuracy judge。判断 Answer 是否真正完成 Question 意图。"
        "不重判编译，不读取 source chunks，返回合法 JSON。"
    ),
    "difficulty": (
        "你是 Coding QA Difficulty judge。按 D1–D4 重标冻结题面。"
        "不淘汰样本，不读取 source chunks，返回合法 JSON。"
    ),
}


def fail_route(config: dict[str, Any], judge_id: str) -> str:
    spec = (config.get("judges") or {}).get(judge_id) or {}
    return str(spec.get("fail_route") or "rejected")


def reject_on_fail(config: dict[str, Any], judge_id: str) -> bool:
    spec = (config.get("judges") or {}).get(judge_id) or {}
    return bool(spec.get("reject_on_fail", True))


def relabel_difficulty(config: dict[str, Any]) -> bool:
    spec = (config.get("judges") or {}).get("difficulty") or {}
    return bool(spec.get("relabel", True))


def run_judge_sequence(
    record: dict[str, Any],
    judge_ids: list[str],
    config: dict[str, Any],
    *,
    complete: Callable[[str, str], dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """Run judges in order. complete(judge_id, prompt) returns parsed JSON.

    Returns (results, route) where route is pass, qa_regeneration_required, or rejected.
    """
    results: dict[str, Any] = {}
    route = "pass"
    for judge_id in judge_ids:
        prompt = PROMPTS[judge_id](record)
        parsed = VALIDATORS[judge_id](complete(judge_id, prompt))
        results[judge_id] = parsed
        if parsed.get("verdict") != "fail" or not reject_on_fail(config, judge_id):
            continue
        route = fail_route(config, judge_id)
        if config.get("stop_on_fail", True):
            break
    return results, route


def merge_judge_results(
    record: dict[str, Any],
    results: dict[str, Any],
    config: dict[str, Any],
    *,
    route: str,
) -> dict[str, Any]:
    output = dict(record)
    existing = dict(output.get("qa_judges") or {})
    existing.update(results)
    output["qa_judges"] = existing
    output["qa_judge_route"] = route
    difficulty = results.get("difficulty")
    if isinstance(difficulty, dict) and relabel_difficulty(config):
        judged = str(difficulty.get("judged_difficulty") or "")
        if judged:
            output["judged_difficulty"] = judged
    if route == "pass":
        return output
    output["status"] = route
    return output
