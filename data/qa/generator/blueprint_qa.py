"""Task Blueprint driven QA generation and Question-only verification.

Raw source chunks are used while planning a Task Blueprint. The QA model and
Question verifier consume the Blueprint as their technical source of truth.
Answers are accepted or repaired by Code Validation (validate.sh), not by a
Blueprint Answer verifier. Raw chunks, Skill Cards, OSS paths, and model
thinking are not included in the QA generation request.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from contracts.self_containment import find_self_containment_issues
from generator.connected_qa_policy import find_source_binding_issues
from generator.task_taxonomy import ALL_TASK_TYPES, native_task_type
from scripts.blueprint_static_lint import (
    allowed_world_names,
    find_question_world_issues,
)


TASK_TYPES = set(ALL_TASK_TYPES)
DIFFICULTIES = {"D1", "D2", "D3", "D4"}
REQUIRED_BLUEPRINT_FIELDS = {
    "task_id",
    "node_ids",
    "task_type",
    "difficulty",
    "scenario",
    "required_capabilities",
    "required_commands",
    "required_solution_elements",
    "forbidden_assumptions",
    "source_chunks",
}
FORBIDDEN_GENERATION_FIELDS = {
    "thinking",
    "thinking_chain",
    "chain_of_thought",
    "native_thinking",
    "reasoning_trace",
    "answer_claims",
    "evidence",
    "source_chunks",
}
# Question-verifier verdicts. "unverifiable" is the CORE-101 (2026-09-05)
# transitional third verdict: the Question is well-formed but contains
# judgeable semantic points that neither the question-internal givens nor
# the cited source-chunk evidence can support, so no trustworthy reference
# answer can be produced. It routes to question-side regeneration, never to
# Answer repair. (Final vocabulary awaits the CORE-100 judge spec.)
QUESTION_VERDICTS = {"pass", "reject", "unverifiable"}
PROJECT_ROOT = Path(__file__).resolve().parents[1]
ANSWER_FENCE_RE = re.compile(
    r"```(?:[\w.+-]*)[^\n]*\bfilename=([^\s\n`]+)[^\n]*\n(.*?)```",
    re.DOTALL,
)
CANONICAL_CONTRACT_FIELDS = {
    "validator_route",
    "fixture_id",
    "working_directory",
    "entrypoint",
    "context_files",
    "answer_files",
    "output_artifacts",
    "max_files",
}


def _file_specs(value: Any) -> list[dict[str, Any]]:
    """Normalize string/object file declarations from Blueprint V2."""
    if not isinstance(value, list):
        return []
    output: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            output.append({"path": item.strip()})
        elif isinstance(item, dict) and str(item.get("path") or "").strip():
            output.append(dict(item))
    return output


def project_contract(blueprint: dict[str, Any], software: str) -> dict[str, Any]:
    """Return the per-task project contract used by prompts and gates.

    Older blueprints have no project contract. They keep a narrow KLayout
    fallback for compatibility; every other software is allowed to declare
    its own single- or multi-file answer shape.
    """
    raw = blueprint.get("project_contract")
    if not isinstance(raw, dict):
        raw = blueprint.get("answer_contract")
    if not isinstance(raw, dict):
        defaults_path = PROJECT_ROOT / "configs" / "blueprint_project_contracts.json"
        if defaults_path.is_file():
            defaults = json.loads(defaults_path.read_text(encoding="utf-8"))
            table = defaults.get("defaults") if isinstance(defaults, dict) else {}
            if isinstance(table, dict):
                needle = software.casefold()
                for name, value in table.items():
                    if str(name).casefold() == needle and isinstance(value, dict):
                        raw = value
                        break
    contract = canonicalize_project_contract(raw if isinstance(raw, dict) else {})
    context = _file_specs(contract.get("context_files"))
    if not context:
        context = _file_specs(blueprint.get("context_files"))
    answers = _file_specs(contract.get("answer_files"))
    if not answers:
        answers = _file_specs(blueprint.get("answer_files"))
    if not answers and software.casefold() == "klayout":
        answers = [{"path": "answer.drc", "required": True, "allowed_suffixes": [".drc", ".lvs", ".rb", ".py", ".lym"]}]
    if context:
        contract["context_files"] = context
    if answers:
        contract["answer_files"] = answers
    return validate_project_contract(contract)


def _answer_filenames(answer: str) -> list[str]:
    return [str(name).strip() for name, _body in ANSWER_FENCE_RE.findall(answer or "")]


def _matches_answer_spec(name: str, item: dict[str, Any]) -> bool:
    path = str(item.get("path") or "")
    if name == path:
        return True
    pattern = str(item.get("path_pattern") or "")
    if pattern:
        expression = re.escape(pattern).replace(r"\*", ".*")
        return re.fullmatch(expression, name) is not None
    return False


def _strip_workdir_prefix(path: str) -> str:
    """学生视角相对路径：去掉 `input/`、`./` 前缀（合同路径与 files_dir 物化对齐）。

    物化器把学生文件写入 work/input（容器内 cwd 即该目录），合同声明的
    context_files/answer_files 必须是相对于该工作目录的路径；历史批次
    的 Blueprint 写成了 `input/xxx`（学生 cwd 视角），这里归一化。
    """
    normalized = path
    while True:
        parts = Path(normalized).parts
        if parts and parts[0] in ("input", ".") and len(parts) > 1:
            normalized = str(Path(*parts[1:]))
            continue
        return normalized


def canonicalize_project_contract(raw: dict[str, Any]) -> dict[str, Any]:
    """Map historical contract aliases onto one stable downstream schema."""
    contract = {
        key: raw[key]
        for key in CANONICAL_CONTRACT_FIELDS
        if key in raw and key != "output_artifacts"
    }
    artifacts: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    for key in ("output_artifacts", "output_files", "artifacts"):
        for item in _file_specs(raw.get(key)):
            path = str(item["path"])
            if path not in seen_paths:
                artifacts.append(item)
                seen_paths.add(path)
    if artifacts:
        contract["output_artifacts"] = artifacts
    for key in ("context_files", "answer_files"):
        values = contract.get(key)
        if not isinstance(values, list):
            continue
        normalized_values: list[Any] = []
        for item in values:
            if isinstance(item, str):
                normalized_values.append(_strip_workdir_prefix(item.strip()))
            elif isinstance(item, dict) and str(item.get("path") or "").strip():
                fixed = dict(item)
                fixed["path"] = _strip_workdir_prefix(str(item["path"]).strip())
                normalized_values.append(fixed)
            else:
                normalized_values.append(item)
        contract[key] = normalized_values
    return contract


def validate_project_contract(contract: dict[str, Any]) -> dict[str, Any]:
    """Validate file declarations before they reach a prompt or materializer."""
    unknown = sorted(set(contract) - CANONICAL_CONTRACT_FIELDS)
    if unknown:
        raise ValueError(f"project_contract has unsupported fields: {unknown}")
    for key in ("context_files", "answer_files", "output_artifacts"):
        values = contract.get(key)
        if values is None:
            continue
        if not isinstance(values, list):
            raise ValueError(f"project_contract.{key} must be an array")
        for item in values:
            path = item if isinstance(item, str) else item.get("path") if isinstance(item, dict) else None
            path = str(path or "")
            if not path or path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path) or ".." in Path(path).parts:
                raise ValueError(f"project_contract.{key} has unsafe path: {path!r}")
    if contract.get("max_files") is not None and int(contract["max_files"]) < 1:
        raise ValueError("project_contract.max_files must be positive")
    return contract


def unwrap_blueprint(value: dict[str, Any]) -> dict[str, Any]:
    nested = value.get("blueprint")
    if not isinstance(nested, dict):
        return dict(value)
    output = dict(nested)
    for key in ("task_id", "node_ids", "source_chunks"):
        if key in value and key not in output:
            output[key] = value[key]
    return output


def validate_task_blueprint(value: dict[str, Any]) -> dict[str, Any]:
    blueprint = unwrap_blueprint(value)
    missing = sorted(REQUIRED_BLUEPRINT_FIELDS - set(blueprint))
    if missing:
        raise ValueError(f"Task Blueprint is missing fields: {missing}")
    task_id = str(blueprint.get("task_id") or "").strip()
    if not task_id:
        raise ValueError("Task Blueprint task_id must be non-empty")
    node_ids = blueprint.get("node_ids")
    if not isinstance(node_ids, list) or not node_ids or not all(
        isinstance(item, str) and item.strip() for item in node_ids
    ):
        raise ValueError("Task Blueprint node_ids must be a non-empty string array")
    if len(set(node_ids)) != len(node_ids):
        raise ValueError("Task Blueprint node_ids must be unique")
    task_type = str(blueprint.get("task_type") or "")
    if task_type not in TASK_TYPES:
        raise ValueError(f"unsupported Task Blueprint task_type: {task_type!r}")
    native = blueprint.get("native_task_type")
    if native is not None and str(native) not in {
        "atomic_coding", "parameterized_code_generation", "code_completion",
        "debugging_code_repair", "workflow_coding", "multi_skill_composition",
    }:
        raise ValueError(f"unsupported native_task_type: {native!r}")
    difficulty = str(blueprint.get("difficulty") or "")
    if difficulty not in DIFFICULTIES:
        raise ValueError(f"unsupported Task Blueprint difficulty: {difficulty!r}")
    scenario = blueprint.get("scenario")
    if not isinstance(scenario, dict):
        raise ValueError("Task Blueprint scenario must be an object")
    for key in ("context", "givens", "goal", "constraints"):
        if key not in scenario:
            raise ValueError(f"Task Blueprint scenario is missing {key!r}")
    for key in (
        "required_capabilities",
        "required_solution_elements",
        "forbidden_assumptions",
        "source_chunks",
    ):
        values = blueprint.get(key)
        if not isinstance(values, list) or not values:
            raise ValueError(f"Task Blueprint {key} must be a non-empty array")
    source_chunks = [str(item) for item in blueprint["source_chunks"]]
    if len(set(source_chunks)) != len(source_chunks):
        raise ValueError("Task Blueprint source_chunks must be unique")
    return blueprint


def blueprint_requires_reasoning(blueprint: dict[str, Any]) -> bool:
    return bool(
        blueprint.get("difficulty") in {"D3", "D4"}
        or native_task_type(str(blueprint.get("task_type") or ""))
        in {
            "debugging_code_repair",
            "multi_skill_composition",
            "workflow_coding",
        }
    )


def stable_split(task_id: str) -> str:
    bucket = int(hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:8], 16) % 100
    if bucket < 90:
        return "train"
    if bucket < 95:
        return "validation"
    return "test"


def infer_blueprint_identity(
    blueprint: dict[str, Any],
    skills: dict[str, dict[str, Any]],
) -> tuple[str, str, str, list[str]]:
    selected = [skills.get(str(node_id)) or {} for node_id in blueprint["node_ids"]]
    software_values = {
        str(item.get("software") or "").strip() for item in selected if item.get("software")
    }
    version_values = {
        str(item.get("version") or "").strip() for item in selected if item.get("version")
    }
    language_values = {
        str(item.get("language") or "").strip().lower()
        for item in selected
        if item.get("language")
    }
    if len(software_values) > 1:
        raise ValueError(f"Blueprint nodes mix software: {sorted(software_values)}")
    if len(version_values) > 1:
        raise ValueError(f"Blueprint nodes mix versions: {sorted(version_values)}")
    software = next(iter(software_values), str(blueprint.get("software") or "Unknown"))
    version = next(iter(version_values), str(blueprint.get("version") or "version_unknown"))
    language = "zh" if "zh" in language_values or "chinese" in language_values else "en"
    primary = selected[0] if selected else {}
    node_path = [str(item) for item in (primary.get("node_path") or [])]
    return software, version, language, node_path


def build_blueprint_qa_prompt(
    *,
    blueprint: dict[str, Any],
    software: str,
    version: str,
    language: str,
    prompt_version: str = "v1",
    evidence_chunks: list[dict[str, Any]] | None = None,
) -> str:
    """Build one QA-generation request from a Blueprint only.

    prompt_version="v2" adds an explicit step list and a pre-submit
    self-check checklist that mirrors the deterministic generation gate
    one-to-one (language, source-binding, file whitelist, harness promise,
    filename fences, duplicate blocks, JSON schema). Baseline data
    (CORE-22, 2026-09-04) showed ~152 content gate failures concentrated
    in file-world discipline while the rules only appeared deep inside
    rule 10; v2 surfaces them as an ordered procedure plus checklist.

    prompt_version="v3" (CORE-101, 2026-09-05) is the evidence-grounded
    variant: it injects the source-chunk texts as 出题侧 evidence 材料 and
    requires an `evidence` array in the output JSON mapping every judgeable
    semantic point of the Question to either a question-internal given or a
    verbatim chunk quote. Points that cannot be grounded must be rewritten,
    scoped down, or the task skipped. It also adds an explicit-constraint
    self-check for the Answer (题面禁止/仅/不超过类约束逐条核对).
    Requires `evidence_chunks` (chunk dicts with chunk_id + content).
    """

    blueprint = validate_task_blueprint(blueprint)
    if prompt_version == "v3" and not evidence_chunks:
        raise ValueError("v3 evidence-grounded prompt requires evidence_chunks")
    generation_blueprint = dict(blueprint)
    generation_blueprint.pop("source_chunks", None)
    contract = project_contract(blueprint, software)
    context_files = contract.get("context_files") or []
    answer_files = contract.get("answer_files") or []
    max_files = contract.get("max_files")
    if max_files is None and answer_files:
        max_files = len(answer_files)
    file_rule = (
        f"Answer 必须交付不超过 {max_files} 个文件，并使用 project_contract 中声明的路径。"
        if max_files
        else "Answer 必须交付 project_contract 声明的全部文件；单文件和多文件都按声明执行。"
    )
    suffix_rule = ""
    if answer_files:
        suffixes = sorted({str(suffix) for item in answer_files for suffix in (item.get("allowed_suffixes") or [])})
        if suffixes:
            suffix_rule = f"允许后缀为 {', '.join(suffixes)}。"
        if any(item.get("path_pattern") for item in answer_files if isinstance(item, dict)):
            suffix_rule += "若声明了 path_pattern，必须根据任务语义选择一个具体文件名，并在 Question 中写出该文件名。"
    context_rule = (
        "Question 必须逐字写出每个 visible_in_question=true 的 context_files.path，并说明文件角色与"
        "是否可修改；必须逐字写出学生需要交付的 answer_files.path。"
        if context_files
        else "Question 必须写出 Blueprint 已声明的学生交付文件、输入和工程上下文。"
    )
    klayout_rule = ""
    if software.casefold() == "klayout":
        klayout_rule = (
            "KLayout runset 任务中，DRC 使用 .drc，LVS 使用 .lvs，纯 Ruby API 使用 .rb，"
            "pya Python 宏使用 .py，宏文件使用 .lym。固定输入只有 input.oas 与 schematic.cdl。"
            "题目需要的其他 cell、instance、query、配置和期望值必须直接写在题面中，并由学生"
            "runset 在内存中或临时文件中自行创建。Answer 不得读取任何未声明文件；缺少可选对象时"
            "必须安全处理并正常退出。KLayout 的硬验收只要求语法/API 可解析且执行 exit 0。"
        )
    allowed_files = sorted(allowed_world_names(contract))
    world_rule = (
        "10. 题面世界的文件白名单是："
        + (", ".join(allowed_files) if allowed_files else "(empty)")
        + "。Question 不得点名白名单以外的文件，也不得声称 harness 会提供 C++/DPI/"
        "Makefile/testbench/技术文件或其它未声明实现。如果任务离开这些文件就无法执行，"
        "必须 generation_status=skip，而不是编造 harness。"
    )
    if prompt_version == "v3":
        opening = (
            "请只根据下面的 Task Blueprint 与 Evidence 材料，一次生成一组具体 Coding Question 和 Answer。"
            "Evidence 材料是出题侧证据，Task Blueprint 是任务规范；Question 和 Answer 都不得提及、引用或"
            "暗示 Blueprint、chunk、Evidence、User Guide、OSS、教师材料或 verifier。"
            "不要生成、保存或输出 thinking、思维链、thinking draft、reasoning trace 或 answer_claims。\n\n"
            "生成步骤（严格按序执行，每步完成后再进入下一步）：\n"
            "步骤1 读取 Task Blueprint、project_contract 与 Evidence 材料，确定文件世界：学生交付文件是"
            " answer_files；可见输入是 visible_in_question=true 的 context_files；"
            "验证器/harness 侧文件绝不写进题面。\n"
            "步骤2 起草 Question：只写场景、给定输入、固定对象、可验收目标和交付物；"
            "不写任何解法细节（函数名、命令、参数值、调用表达式、代码骨架）。\n"
            "步骤2.5 evidence 标注：逐条列出题面中每个可判定语义点（事实陈述、参数值、命令名、数值、"
            "行为承诺、文件内容），每个点必须二选一给出支撑——(a) basis=given：该点在题面内已完整"
            "写明，学生不依赖外部资料即可判定；或 (b) basis=chunk：给出 chunk_id 与 Evidence 材料中的"
            "逐字引文 quote。任何一点两种支撑都给不出时，必须当场改写为题面内给定或缩小题面范围；"
            "改写后仍标不出的，整题返回 generation_status=skip，不要硬出题。\n"
            "步骤3 起草 Answer：每个交付文件恰好一个带 filename= 相对路径的代码块，"
            "代码完整可执行，无 TODO、占位符或省略。\n"
            "步骤3.5 显式约束自查：从题面提取显式约束清单（禁止事项、仅限、不超过、必须保持、版本/格式"
            "限制、交付物清单），逐条核对 Answer 是否满足、是否引入了题面未要求的文件、声明或行为；"
            "任何违反先自我修订 Answer，再重新核对，全部通过后才可输出。\n"
            "步骤4 对照下面的输出前自检清单逐项核对 Question、Answer 与 evidence 数组；任何一项答“否”"
            "就在本步修正后再核对，全部通过后才输出。\n\n"
            "输出前自检清单（每一项都必须为“是”，否则不得输出）：\n"
            f"A. 输出 JSON 的 language 字段为 {language!r}，且 Question、Answer 全文语言一致。\n"
            "B. Question 与 Answer 中没有 the report / this section / the prototype / reported a / "
            "reported to 等依赖外部资料的指代，也没有 blueprint、chunk、evidence、User Guide、"
            "verifier、教师材料等字样，也不含任何 chunk_id 字符串。\n"
            "C. Question 中点名的每个文件都属于第 10 条文件白名单。典型禁止点名（除非明确"
            "出现在白名单中）：verilated.h、Vdut.h、vdut*.h、vmake*.mk、makefile、obj_dir/ "
            "下的生成物、testbench 实现文件、DPI/C++ 支撑文件。\n"
            "D. Question 没有承诺 harness 会提供任何实现、脚本、Makefile、C++/DPI 组件或"
            "技术文件；任务若依赖这类未物化对象，返回 generation_status=skip，不要编造 harness。\n"
            "E. Answer 中每个声明的交付文件恰好一个 filename= 代码块，路径与 project_contract "
            "完全一致；不存在同名重复块，也不存在草稿版与修正版两个代码块。\n"
            "F. 每个 visible_in_question=true 的 context_files.path 已逐字写入 Question，"
            "并说明了文件角色与是否可修改。\n"
            "G. evidence 数组覆盖题面每个可判定语义点：basis=given 的点题面已完整写明；"
            "basis=chunk 的点 chunk_id 存在于 Evidence 材料且 quote 为其逐字子串；无任何空 claim、"
            "空 quote 或指向 Evidence 材料之外的 chunk_id。\n"
            "H. Answer 逐条满足题面显式约束，没有题面禁止的内容，也没有添加题面未要求的文件、"
            "声明或行为。\n"
            "I. 输出 JSON 只含 generation_status、task_id、question、answer、language、evidence "
            "六个字段（skip 时为 generation_status、task_id、skip_reason、skip_detail），无其它字段。\n\n"
            "规则：\n"
        )
    elif prompt_version == "v2":
        opening = (
            "请只根据下面的 Task Blueprint，一次生成一组具体 Coding Question 和 Answer。"
            "Task Blueprint 已完成对原始资料的任务规划，本次不得索取、检索或引用 source chunks。"
            "不要生成、保存或输出 thinking、思维链、thinking draft、reasoning trace、证据 quote 或"
            "answer_claims。\n\n"
            "生成步骤（严格按序执行，每步完成后再进入下一步）：\n"
            "步骤1 读取 Task Blueprint 与 project_contract，确定文件世界：学生交付文件是"
            " answer_files；可见输入是 visible_in_question=true 的 context_files；"
            "验证器/harness 侧文件绝不写进题面。\n"
            "步骤2 起草 Question：只写场景、给定输入、固定对象、可验收目标和交付物；"
            "不写任何解法细节（函数名、命令、参数值、调用表达式、代码骨架）。\n"
            "步骤3 起草 Answer：每个交付文件恰好一个带 filename= 相对路径的代码块，"
            "代码完整可执行，无 TODO、占位符或省略。\n"
            "步骤4 对照下面的输出前自检清单逐项核对 Question 和 Answer；任何一项答“否”"
            "就在本步修正后再核对，全部通过后才输出。\n\n"
            "输出前自检清单（每一项都必须为“是”，否则不得输出）：\n"
            f"A. 输出 JSON 的 language 字段为 {language!r}，且 Question、Answer 全文语言一致。\n"
            "B. Question 与 Answer 中没有 the report / this section / the prototype / reported a / "
            "reported to 等依赖外部资料的指代，也没有 blueprint、chunk、User Guide、verifier、"
            "教师材料等字样。\n"
            "C. Question 中点名的每个文件都属于第 10 条文件白名单。典型禁止点名（除非明确"
            "出现在白名单中）：verilated.h、Vdut.h、vdut*.h、vmake*.mk、makefile、obj_dir/ "
            "下的生成物、testbench 实现文件、DPI/C++ 支撑文件。\n"
            "D. Question 没有承诺 harness 会提供任何实现、脚本、Makefile、C++/DPI 组件或"
            "技术文件；任务若依赖这类未物化对象，返回 generation_status=skip，不要编造 harness。\n"
            "E. Answer 中每个声明的交付文件恰好一个 filename= 代码块，路径与 project_contract "
            "完全一致；不存在同名重复块，也不存在草稿版与修正版两个代码块。\n"
            "F. 每个 visible_in_question=true 的 context_files.path 已逐字写入 Question，"
            "并说明了文件角色与是否可修改。\n"
            "G. 输出 JSON 只含 generation_status、task_id、question、answer、language 五个字段"
            "（skip 时为 generation_status、task_id、skip_reason、skip_detail），无其它字段。\n\n"
            "规则：\n"
        )
    else:
        opening = (
            "请只根据下面的 Task Blueprint，一次生成一组具体 Coding Question 和 Answer。"
            "Task Blueprint 已完成对原始资料的任务规划，本次不得索取、检索或引用 source chunks。"
            "不要生成、保存或输出 thinking、思维链、thinking draft、reasoning trace、证据 quote 或"
            "answer_claims。\n\n"
            "规则：\n"
        )
    return (
        opening
        + "1. Question 是学生最终看到的完整工程任务，必须自然、自包含，并给出完成任务所需的输入、"
        "约束、固定对象和交付物。不得提及 Blueprint、Skill Card、chunk、User Guide、OSS、教师"
        "材料或 verifier。" + context_rule + "\n"
        "2. Question 是唯一学生合同，必须让读者只看 Question 就能识别技术对象、输入、接口、"
        "必要边界条件、验收行为、交付文件和非通用符号/单位；任何只存在于 Blueprint、source"
        " chunk、evidence 或私有 oracle 中、但会改变 Answer 判定的要求，都必须先转写进 Question"
        "的可观察合同，或删除该隐藏要求。Answer 直接完成 Question。" + file_rule + "每个文件必须使用 markdown fence，信息行带 filename=相对路径。"
        + suffix_rule + klayout_rule + "不要只写散文命令。代码、配置和脚本必须完整，无 TODO、占位符、伪代码省略和未定义对象。\n"
        "3. 先建立 Question→Answer 合同。凡是会改变 Answer 是否正确、完整或可验收的"
        " Blueprint 要求，必须转译成 Question 中学生可直接理解和执行的场景、输入、接口、"
        "行为、边界、交付物或验收条件；不能只留在 Blueprint 里再暗中要求 Answer 满足。"
        "required_commands 只有在 Question 明确要求学生运行时才属于学生合同，否则是教师侧"
        "entrypoint 细节。required_solution_elements 只有在它们是题目明确要求的实现形式时"
        "才能约束 Answer；纯实现偏好不得偷偷变成 Answer 硬约束。Question 仍不得泄漏具体"
        "解法：不要把 Answer 将使用的函数名、选择器、命令、参数值、调用表达式、组合方式"
        "或代码骨架直接写进题面。学生读完 Question 后应能确定正确行为和交付边界，并自行"
        "决定实现方式。scenario.givens 中由 harness 固定执行的命令、"
        "不可修改脚本内容和验收命令可以进入 Question；需要学生自行写出的解法命令留在 Answer。\n"
        "4. Question 必须给出学生可观察的验收条件。validator_route、adapter、教师侧 working_directory "
        "和内部 entrypoint 保留在教师合同中；只有当命令由学生运行、脚本由学生编写，或 cwd 直接决定"
        "题面相对路径时，才把相应内容写入 Question。\n"
        "5. 固定软件和版本用于约束语法；不得自行切换软件、版本、命令体系或文件格式。\n"
        f"6. 输出语言为 {'中文' if language == 'zh' else '英文'}。"
        + (
            "Question、Answer 的说明文字和 JSON language 字段都必须是英文（language=en）；"
            "即使 Blueprint 是中文，也必须先翻译，不得照抄中文叙述。\n"
            if language == "en"
            else "\n"
        )
        + "7. 禁止使用依赖原资料上下文的指代，例如 “the report”, “this report”, “reported a”, "
        "“reported to”, “this section”, “the section”, “the prototype”。必须改写为题面内已明确"
        "命名的文件、工具输出或对象。\n"
        "8. 每个交付文件在 Answer 中只能出现一次；不得给草稿版和修正版两个同名代码块。"
        "每个代码块必须使用 `filename=相对路径`，不得把文件名当作 fence 语言标签。\n"
        + world_rule
        + (
            '\n11. 输出严格 JSON：'
            '{"generation_status":"generated","task_id":"...","question":"...",'
            '"answer":"...","language":"zh|en","evidence":[{"claim":"...","basis":"given|chunk",'
            '"chunk_id":"...（basis=chunk 时必填，必须是 Evidence 材料中的 chunk_id）",'
            '"quote":"...（basis=chunk 时为 Evidence 材料中的逐字引文）"}]}。'
            "Blueprint 无法形成有效 QA 时返回 generation_status=skip、task_id、skip_reason 和 skip_detail。\n\n"
            if prompt_version == "v3"
            else "\n11. 输出严格 JSON："
            '{"generation_status":"generated","task_id":"...","question":"...",'
            '"answer":"...","language":"zh|en"}。Blueprint 无法形成有效 QA 时返回 '
            "generation_status=skip、task_id、skip_reason 和 skip_detail。\n\n"
        )
        + "Blueprint identity：\n"
        + json.dumps(
            {"software": software, "version": version, "language": language, "project_contract": contract},
            ensure_ascii=False,
            indent=2,
        )
        + "\n\nTask Blueprint：\n"
        + json.dumps(generation_blueprint, ensure_ascii=False, indent=2)
        + (
            "\n\nEvidence 材料（出题侧证据，仅用于步骤2.5 的标注；Question 与 Answer 不得提及或引用）：\n"
            + json.dumps(
                [
                    {
                        "chunk_id": chunk["chunk_id"],
                        "page": chunk.get("page"),
                        "content": str(chunk.get("content") or "")[:4000],
                    }
                    for chunk in (evidence_chunks or [])
                ],
                ensure_ascii=False,
                indent=2,
            )
            if prompt_version == "v3"
            else ""
        )
    )


def _format_visibility_errors(field: str, text: str) -> list[str]:
    errors = []
    for issue in find_self_containment_issues(text):
        errors.append(f"{field} is not self-contained: {issue['excerpt']!r}")
    for issue in find_source_binding_issues(text):
        errors.append(f"{field} is source-bound: {issue['excerpt']!r}")
    lowered = text.lower()
    for token in ("task blueprint", "blueprint", "chunk_id", "source chunk", "user guide chunk"):
        if token in lowered:
            errors.append(f"{field} leaks planning context: {token}")
    return errors


def validate_blueprint_qa_response(
    response: dict[str, Any],
    *,
    blueprint: dict[str, Any],
    language: str,
    software: str | None = None,
    require_evidence: bool = False,
) -> dict[str, Any]:
    blueprint = validate_task_blueprint(blueprint)
    forbidden_fields = set(FORBIDDEN_GENERATION_FIELDS)
    if require_evidence:
        # v3 (CORE-101): the evidence array is required generation metadata;
        # it is stripped from any student-facing downstream artifact and the
        # chunk-id leak guard below keeps it out of the Question/Answer text.
        forbidden_fields.discard("evidence")
    forbidden = sorted(forbidden_fields & set(response))
    if forbidden:
        raise ValueError(f"QA response contains forbidden downstream fields: {forbidden}")
    status = str(response.get("generation_status") or "generated")
    if status == "skip":
        detail = str(response.get("skip_detail") or "").strip()
        if not detail:
            raise ValueError("skipped QA must provide skip_detail")
        return {
            "generation_status": "skip",
            "task_id": blueprint["task_id"],
            "skip_reason": str(response.get("skip_reason") or "insufficient_blueprint"),
            "skip_detail": detail,
        }
    if status != "generated":
        raise ValueError("generation_status must be generated or skip")
    if str(response.get("task_id") or "") != blueprint["task_id"]:
        raise ValueError("QA task_id does not match Task Blueprint")
    question = str(response.get("question") or "").strip()
    answer = str(response.get("answer") or "").strip()
    if not question or not answer:
        raise ValueError("QA question and answer must be non-empty")
    visibility_errors = [
        *_format_visibility_errors("question", question),
        *_format_visibility_errors("answer", answer),
    ]
    if visibility_errors:
        raise ValueError("; ".join(visibility_errors))
    contract = project_contract(blueprint, str(software or blueprint.get("software") or ""))
    context_files = contract.get("context_files") or []
    missing_context = [
        str(item["path"])
        for item in context_files
        if item.get("visible_in_question", True) and str(item["path"]) not in question
    ]
    if missing_context:
        raise ValueError(f"Question must name context files: {missing_context}")
    declared_answers = [
        str(item["path"])
        for item in (contract.get("answer_files") or [])
        if item.get("required", True)
        and not any(marker in str(item["path"]) for marker in ("<", ">", "{", "}"))
    ]
    answer_names = _answer_filenames(answer)
    duplicate_answers = sorted(
        {name for name in answer_names if answer_names.count(name) > 1}
    )
    if duplicate_answers:
        raise ValueError(
            f"Answer contains duplicate filename blocks: {duplicate_answers}"
        )
    if declared_answers and not answer_names:
        raise ValueError(
            "Answer must use one filename= fence for every declared answer file"
        )
    if declared_answers:
        missing_answers = [name for name in declared_answers if name not in answer_names]
        if missing_answers:
            raise ValueError(f"Answer is missing declared files: {missing_answers}")
    answer_specs = [
        item for item in (contract.get("answer_files") or []) if isinstance(item, dict)
    ]
    undeclared_answers = [
        name
        for name in answer_names
        if answer_specs and not any(_matches_answer_spec(name, item) for item in answer_specs)
    ]
    if undeclared_answers:
        raise ValueError(f"Answer contains undeclared files: {undeclared_answers}")
    if contract.get("max_files") is not None and answer_names:
        if len(answer_names) > int(contract["max_files"]):
            raise ValueError(
                f"Answer has {len(answer_names)} files; max_files={contract['max_files']}"
            )
    if response.get("language") != language:
        raise ValueError(f"QA language must equal {language!r}")
    world_errors = find_question_world_issues(question, contract)
    if world_errors:
        raise ValueError("; ".join(world_errors))
    evidence: list[dict[str, Any]] | None = None
    if require_evidence:
        evidence = _validate_evidence_annotations(
            response.get("evidence"), question=question, answer=answer
        )
    return {
        "generation_status": "generated",
        "task_id": blueprint["task_id"],
        "question": question,
        "answer": answer,
        "language": language,
        **({"answer_files": answer_names} if answer_names else {}),
        **({"evidence": evidence} if evidence is not None else {}),
    }


def _validate_evidence_annotations(
    value: Any,
    *,
    question: str,
    answer: str,
) -> list[dict[str, Any]]:
    """Validate the v3 evidence array and enforce the leak guard.

    Every entry maps one judgeable semantic point of the Question to either a
    question-internal given (basis=given) or a verbatim source-chunk quote
    (basis=chunk). chunk_id strings must never appear inside the student
    facing Question/Answer text.
    """

    if not isinstance(value, list) or not value:
        raise ValueError("v3 QA response must provide a non-empty evidence array")
    if len(value) > 64:
        raise ValueError("evidence array exceeds 64 entries")
    cleaned: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"evidence[{index}] must be an object")
        claim = str(item.get("claim") or "").strip()
        if not claim:
            raise ValueError(f"evidence[{index}].claim must be non-empty")
        basis = str(item.get("basis") or "").strip().casefold()
        chunk_id = str(item.get("chunk_id") or "").strip()
        quote = str(item.get("quote") or "").strip()
        if basis not in {"given", "chunk"}:
            raise ValueError(f"evidence[{index}].basis must be given|chunk")
        if basis == "chunk" and (not chunk_id or not quote):
            raise ValueError(
                f"evidence[{index}] with basis=chunk requires chunk_id and quote"
            )
        if basis == "given" and not quote:
            quote = ""  # given 支撑无需引文
        if chunk_id and (chunk_id in question or chunk_id in answer):
            raise ValueError(
                f"evidence[{index}] leaks chunk_id into student-facing text: {chunk_id!r}"
            )
        cleaned.append(
            {"claim": claim, "basis": basis, **({"chunk_id": chunk_id} if chunk_id else {}), "quote": quote}
        )
    return cleaned


def _blueprint_oracle(blueprint: dict[str, Any]) -> dict[str, Any]:
    return {
        "scenario": blueprint["scenario"],
        "required_capabilities": blueprint["required_capabilities"],
        "required_commands": blueprint["required_commands"],
        "required_solution_elements": blueprint["required_solution_elements"],
        "forbidden_assumptions": blueprint["forbidden_assumptions"],
        "project_contract": project_contract(
            blueprint, str(blueprint.get("software") or "")
        ),
    }


def build_blueprint_question_verification_prompt(
    record: dict[str, Any],
    *,
    evidence_chunks: list[dict[str, Any]] | None = None,
) -> str:
    """Verify only the Question against the Task Blueprint. Do not judge Answer.

    With `evidence_chunks` (CORE-101 v3 verifier) the prompt additionally
    checks evidence coverage: every judgeable semantic point of the Question
    must be supported by question-internal givens or by a verbatim quote from
    the provided source chunks, and the verdict becomes three-way
    pass / reject / unverifiable.
    """

    blueprint = validate_task_blueprint(record["task_blueprint"])
    qa = record["qa"]
    contract = project_contract(
        blueprint, str(record.get("software") or blueprint.get("software") or "")
    )
    allowed_files = sorted(allowed_world_names(contract))
    if evidence_chunks is not None:
        return (
            "你是严格的 Coding QA Question verifier。只判断 Question 与 Blueprint、Evidence 材料"
            "的对齐，不读取 Answer。一次性完成下面全部检查，只输出一个 JSON。\n\n"
            "检查顺序：\n"
            "1. Question 是否对应 Blueprint 的同一任务：目标、输入、约束、固定对象和交付物是否"
            "一致，学生能否只凭题面开工。\n"
            "2. Question 必须自包含，不得泄漏 Blueprint、Skill Card、chunk、Evidence、User Guide、"
            "OSS、教师材料或 verifier，也不得包含任何 chunk_id 字符串。\n"
            "3. Question 不得写成完整解法或最终代码；具体实现留给 Answer。\n"
            "4. Question 不得切换软件、版本、命令体系或文件格式。\n"
            "5. project_contract 中每个 visible_in_question=true 的 context_files.path 和每个学生交付的"
            "answer_files.path 必须在题面中明确；多文件项目必须给出完整可见文件清单和角色。内部"
            "validator_route、adapter、教师侧 working_directory 与 entrypoint 无需逐字暴露。命令由学生运行、"
            "脚本由学生编写，或 cwd 影响题面路径时，题面必须说明对应命令或路径基准。\n"
            "6. 文件世界：题面点到的文件必须属于白名单 "
            + json.dumps(allowed_files, ensure_ascii=False)
            + "。不得假设 harness 额外提供 C++/DPI/Makefile/testbench/技术文件。"
            "若 Blueprint 本身要求这些未物化文件，判 reject 且 issue_type=blueprint_unexecutable。\n"
            "7. 禁止 source-bound 措辞：the report / this section / the prototype。\n"
            "8. evidence 覆盖性（核心新增检查）：把题面拆成可判定语义点（事实陈述、参数值、命令名、"
            "数值、行为承诺、文件内容要求），逐点判定支撑来源——(a) 题面内已完整给定；或 (b) 能在"
            " Evidence 材料中找到逐字出处。(qa.evidence 数组可作为标注线索，但以 Evidence 材料原文为准"
            "复核：quote 必须是材料逐字子串，chunk_id 必须存在。) 存在任一想不出处的语义点时记入"
            " unsupported_points。\n"
            "9. 三分判定（status 与 question_verdict 必须相同）：\n"
            "   - pass：题面可冻结，且全部可判定语义点有支撑，issues 为空。\n"
            "   - reject：题面自身缺陷——与 Blueprint 冲突、不自包含、泄漏、虚构 harness、"
            "缺少必要输入/交付物；issues 必填。\n"
            "   - unverifiable：题面形式合格，但存在超出 Evidence 材料与题面给定可支撑范围的语义点"
            "（reference 无法被证据支撑，出题超出 evidence 覆盖）；issues 必填，逐点写清。\n"
            "   本阶段不修 Question。\n"
            "10. issues 只描述题面问题，不代写新 Question 或 Answer。\n\n"
            "输出严格 JSON："
            '{"status":"pass|reject|unverifiable","question_verdict":"pass|reject|unverifiable",'
            '"summary":"...","evidence_coverage":{"total_points":0,"supported":0,'
            '"unsupported_points":[{"point":"...","reason":"..."}]},"issues":[{"issue_type":"...",'
            '"severity":"minor|major","question_span":"...","requirement":"...","reason":"..."}]}。\n\n'
            "Task Blueprint oracle：\n"
            + json.dumps(_blueprint_oracle(blueprint), ensure_ascii=False, indent=2)
            + "\n\nProject contract：\n"
            + json.dumps(contract, ensure_ascii=False, indent=2)
            + "\n\nAllowed files：\n"
            + json.dumps(allowed_files, ensure_ascii=False)
            + "\n\nEvidence 材料（source chunk 原文，仅用于 evidence 覆盖性检查）：\n"
            + json.dumps(
                [
                    {
                        "chunk_id": chunk["chunk_id"],
                        "page": chunk.get("page"),
                        "content": str(chunk.get("content") or "")[:4000],
                    }
                    for chunk in evidence_chunks
                ],
                ensure_ascii=False,
                indent=2,
            )
            + "\n\nQA evidence 标注（生成侧自报，仅供复核）：\n"
            + json.dumps(qa.get("evidence") or [], ensure_ascii=False)
            + "\n\nCandidate Question：\n"
            + str(qa["question"])
        )
    return (
        "你是严格的 Coding QA Question verifier。只判断 Question 与 Blueprint 的对齐，"
        "不读取 Answer。一次性完成下面全部检查，只输出一个 JSON。\n\n"
        "检查顺序：\n"
        "1. Question 是否对应 Blueprint 的同一任务：目标、输入、约束、固定对象和交付物是否"
        "一致，学生能否只凭题面开工。\n"
        "2. Question 必须自包含，不得泄漏 Blueprint、Skill Card、chunk、User Guide、OSS、"
        "教师材料或 verifier。\n"
        "3. Question 不得写成完整解法或最终代码；具体实现留给 Answer。\n"
        "4. Question 不得切换软件、版本、命令体系或文件格式。\n"
        "5. project_contract 中每个 visible_in_question=true 的 context_files.path 和每个学生交付的"
        "answer_files.path 必须在题面中明确；多文件项目必须给出完整可见文件清单和角色。内部"
        "validator_route、adapter、教师侧 working_directory 与 entrypoint 无需逐字暴露。命令由学生运行、"
        "脚本由学生编写，或 cwd 影响题面路径时，题面必须说明对应命令或路径基准。\n"
        "6. 文件世界：题面点到的文件必须属于白名单 "
        + json.dumps(allowed_files, ensure_ascii=False)
        + "。不得假设 harness 额外提供 C++/DPI/Makefile/testbench/技术文件。"
        "若 Blueprint 本身要求这些未物化文件，判 reject 且 issue_type=blueprint_unexecutable。\n"
        "7. 禁止 source-bound 措辞：the report / this section / the prototype。\n"
        "8. 题面可冻结时 pass；题面与 Blueprint 冲突、缺少必要输入/交付物、虚构 harness、"
        "或 Blueprint 自身不足以致无法冻结时 reject。本阶段不修 Question。\n"
        "9. issues 只描述题面问题，不代写新 Question 或 Answer。\n\n"
        "输出严格 JSON："
        '{"status":"pass|reject","question_verdict":"pass|reject","summary":"...",'
        '"issues":[{"issue_type":"...","severity":"minor|major",'
        '"question_span":"...","requirement":"...","reason":"..."}]}。\n\n'
        "Task Blueprint oracle：\n"
        + json.dumps(_blueprint_oracle(blueprint), ensure_ascii=False, indent=2)
        + "\n\nProject contract：\n"
        + json.dumps(contract, ensure_ascii=False, indent=2)
        + "\n\nAllowed files：\n"
        + json.dumps(allowed_files, ensure_ascii=False)
        + "\n\nCandidate Question：\n"
        + str(qa["question"])
    )


def validate_blueprint_question_verification(response: dict[str, Any]) -> dict[str, Any]:
    status = str(response.get("status") or "")
    question_verdict = str(response.get("question_verdict") or "")
    if status not in QUESTION_VERDICTS:
        raise ValueError("question verification status must be pass|reject|unverifiable")
    if question_verdict not in QUESTION_VERDICTS:
        raise ValueError("question_verdict must be pass|reject|unverifiable")
    if status != question_verdict:
        raise ValueError("status must equal question_verdict")
    if "answer_verdict" in response or "requirement_checks" in response:
        raise ValueError("question verification must not judge Answer")
    issues = response.get("issues")
    if not isinstance(issues, list):
        raise ValueError("issues must be an array")
    if status == "pass" and issues:
        raise ValueError("pass conflicts with non-empty issues")
    if status in {"reject", "unverifiable"} and not issues:
        raise ValueError(f"{status} Question must include issues")
    result = {
        "schema_version": "blueprint-question-verification-v1",
        "status": status,
        "question_verdict": question_verdict,
        "summary": str(response.get("summary") or ""),
        "issues": issues,
    }
    coverage = response.get("evidence_coverage")
    if coverage is not None:
        if not isinstance(coverage, dict):
            raise ValueError("evidence_coverage must be an object")
        result["evidence_coverage"] = coverage
    return result


def answer_repair_eligible(record: dict[str, Any]) -> tuple[bool, str]:
    verification = record.get("blueprint_question_verification") or {}
    if verification.get("question_verdict") != "pass":
        return False, "question_requires_full_qa_regeneration"
    code_validation = record.get("code_validation") or {}
    if code_validation.get("passed"):
        return False, "no_answer_repair_requested"
    if "passed" not in code_validation:
        return False, "code_validation_not_run"
    return True, "code_validation_repair"


_CONSTRAINT_MARKERS = (
    "禁止",
    "不得",
    "不应",
    "只能",
    "仅限",
    "仅",
    "不超过",
    "至多",
    "至少",
    "不要",
    "保持",
    "no more than",
    "must not",
    "do not",
    "don't",
    "only",
    "at most",
    "at least",
    "exactly",
    "never",
    "keep",
)


def question_explicit_constraints(question: str, limit: int = 12) -> list[str]:
    """Extract candidate explicit-constraint sentences from a frozen Question.

    Used by the Answer repair prompt (CORE-101) so constraint violations are
    handled with the same priority as compile/lint failures. Heuristic only:
    the repair model must still verify each candidate against the full text.
    """

    sentences = re.split(r"(?<=[。！？.!?\n])\s*", question)
    picked = [
        sentence.strip()
        for sentence in sentences
        if sentence.strip()
        and any(marker in sentence.casefold() for marker in _CONSTRAINT_MARKERS)
    ]
    return picked[:limit]


def build_answer_repair_prompt(record: dict[str, Any]) -> str:
    blueprint = validate_task_blueprint(record["task_blueprint"])
    qa = record["qa"]
    code_validation = dict(record.get("code_validation") or {})
    code_validation.pop("details", None)
    contract = project_contract(
        blueprint, str(record.get("software") or blueprint.get("software") or "")
    )
    answer_files = contract.get("answer_files") or []
    max_files = contract.get("max_files")
    file_rule = (
        f"按 project_contract 交付不超过 {max_files} 个文件。"
        if max_files
        else "按 project_contract 交付全部声明文件，允许多个 filename= fence。"
    )
    suffixes = sorted({str(s) for item in answer_files for s in (item.get("allowed_suffixes") or [])})
    suffix_rule = f"允许后缀：{', '.join(suffixes)}。" if suffixes else ""
    constraints = question_explicit_constraints(str(qa["question"]))
    constraint_block = (
        "\n\nFrozen Question 的显式约束（从题面抽取的候选约束句，须逐条满足）：\n"
        + json.dumps(constraints, ensure_ascii=False, indent=2)
        if constraints
        else ""
    )
    return (
        "修正下面 Coding QA 的 Answer。Question 已冻结，必须逐字保持不变；本次响应禁止返回"
        "question 字段。不要请求或引用 source chunks，不要输出 thinking、思维链、修正过程、"
        "证据 quote 或 answer_claims。\n\n"
        "修正要求（两路同优先级）：\n"
        "1. 若上一轮验证环境执行未通过，根据报错修正 Answer 中的代码内容，使下一次执行能够通过。\n"
        "2. 约束核对：逐条核对下面列出的题面显式约束与题面全部要求——Answer 不得包含题面禁止的"
        "内容（如题面限定“只加等价声明”时不得额外添加其它声明/调用），不得添加题面未要求的文件、"
        "声明、命令或行为；发现违反必须一并修正。"
        + file_rule
        + "每个文件使用 filename= fence。"
        + suffix_rule
        + "严格遵守 project_contract 中的上下文文件名、入口命令和文件依赖；"
        "不要只改一句散文。不要改题面，不要切换软件或版本。"
        "输出严格 JSON：{\"answer\":\"完整修正版\"}。\n\n"
        "Frozen Question：\n"
        + str(qa["question"])
        + constraint_block
        + "\n\nPrevious Answer：\n"
        + str(qa["answer"])
        + "\n\nCode Validation：\n"
        + json.dumps(code_validation, ensure_ascii=False, indent=2)
        + "\n\nTask Blueprint：\n"
        + json.dumps(
            {key: value for key, value in blueprint.items() if key != "source_chunks"},
            ensure_ascii=False,
            indent=2,
        )
        + "\n\nProject contract：\n"
        + json.dumps(contract, ensure_ascii=False, indent=2)
    )


def validate_answer_repair_response(
    response: dict[str, Any],
    *,
    frozen_question: str,
) -> dict[str, Any]:
    if "question" in response:
        raise ValueError("answer repair response must not contain question")
    forbidden = sorted(FORBIDDEN_GENERATION_FIELDS & set(response))
    if forbidden:
        raise ValueError(f"answer repair contains forbidden downstream fields: {forbidden}")
    answer = str(response.get("answer") or "").strip()
    if not answer:
        raise ValueError("answer repair must provide a non-empty answer")
    answer_names = _answer_filenames(answer)
    duplicate_answers = sorted(
        {name for name in answer_names if answer_names.count(name) > 1}
    )
    if duplicate_answers:
        raise ValueError(
            f"Answer contains duplicate filename blocks: {duplicate_answers}"
        )
    visibility_errors = _format_visibility_errors("answer", answer)
    if visibility_errors:
        raise ValueError("; ".join(visibility_errors))
    return {"question": frozen_question, "answer": answer}
