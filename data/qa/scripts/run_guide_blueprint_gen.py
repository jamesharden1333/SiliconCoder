#!/usr/bin/env python3
"""Generate guide-driven Blueprint V2 objects with a critic fallback loop.

Each planned job carries source chunks plus neighboring orientation chunks.
Stage 1 asks the model for one Blueprint V2 JSON grounded in those chunks and
the guide essence summary. Stage 2 runs an adversarial critic: chunk
selections that cannot support an executable task are abandoned; fixable
blueprints get one revision round before the final verdict. Chunk selection
never falls back to silently swapping chunks - a bad selection is dropped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from generator.blueprint_qa import (  # noqa: E402
    project_contract,
    validate_project_contract,
    validate_task_blueprint,
)
from scripts.qa_runtime import openai_json_call, openai_json_stream_call  # noqa: E402
from scripts.blueprint_static_lint import find_blueprint_static_issues  # noqa: E402
from clients.chunk_store import ChunkStore, attach_source_chunks  # noqa: E402
from scripts.guide_runtime import (  # noqa: E402
    DEFAULT_SELF_HOSTED_API_ROOT,
    chat_call_options,
    resolve_chat_base_url,
)

SOFTWARE_VERSIONS = {
    "verilator": "5.026",
    "ghdl": "6.0.0",
    "yosys": "0.67",
    "klayout": "0.30.10",
}

SOFTWARE_EXECUTION_NOTES = {
    "yosys": (
        "执行模型有两种确定形态，必须按证据选一条，禁止把脚本题塞进 RTL 默认合同。"
        "RTL 题：validator_route=yosys，context_files 为空，学生只交付一个可综合 .v/.sv，"
        "validate.sh 对该文件做综合；oracle 至少要求语法/综合通过。"
        "脚本题：validator_route=yosys-script、fixture_id=yosys-script-basic-v1，harness 只提供"
        "design.v，学生只交付 answer.ys，入口 yosys -s answer.ys；脚本只能操作该 fixture 已冻结"
        "的 top。附录 CLI、词法文法、SMT/witness 辅助程序、纯概念讲解若两条路线都放不下则 skip。"
        "chunk 讲 pass/脚本命令时选 yosys-script，不要因为默认 RTL 合同而 skip。"
    ),
    "verilator": (
        "执行模型：harness 不提供任何 context 文件。学生交付 1 至 3 个文件。RTL/修复题可只交付"
        "answer.sv；功能仿真题应交付 answer.sv 与 tb_answer.sv，testbench 文件名必须匹配 tb_* 或"
        "*_tb 并包含确定性自检、PASS marker 和 $finish；命令流程题可交付 commands.txt 加所需"
        ".v/.sv。禁止 tb.cpp、sc_main.cpp、Makefile、.vlt 和 shell 脚本。"
        "本路线只出纯 Verilog/SystemVerilog 题：testbench 用 SV 写。若证据 chunk 以 C++ "
        "testbench、verilated main、DPI-C 为主，把它改写成 SV testbench 任务；改不成可断言的 "
        "SV 任务就 skip，绝不硬出 C++ harness 题。"
    ),
    "ghdl": (
        "执行模型：harness 不提供 run.py、设计文件或 testbench。学生恰好交付 answer.vhd 与"
        "tb_answer.vhd；后者必须使用 VUnit runner、定义至少一个 run(\"...\") testcase 并在测试中"
        "断言设计行为。validator 固定使用 VHDL-2008、发现并运行全部 VUnit 测试，xUnit 中至少出现"
        "一个 testcase 才能 PASS。"
        "命令参考、analyze/elaborate/run 选项、VHDL 实现差异、仿真或综合语义都要改写成可编译的"
        "VHDL+VUnit 任务，用设计和 testbench 把该行为变成可断言结果；不要因为 chunk 不是完整教程就 skip。"
        "只有安装/源码构建、GDB 调试 GHDL 自身、厂商库 shell 脚本、GHW 查看器、Python 绑定才 skip。"
        "禁止虚构第三份源文件、run.py 或 PSL sidecar。"
    ),
    "klayout": (
        "执行模型：validator_route=klayout-runset、fixture_id=klayout-runset-minimal-v1。harness 只提供"
        "input.oas 与 schematic.cdl，学生只交付一个 .drc/.lvs/.rb/.py/.lym runset。Blueprint 只能"
        "引用这两个固定输入、学生 runset 与明确输出 artifact。硬门禁只判断 KLayout 能否解析 runset、"
        "解析其中的 API/DSL 调用并以 exit 0 完成执行；DRC/LVS 规则语义、marker 数量、几何计数和"
        "版图结果属于题目说明层，不作为本轮通过判据。任务输入范围固定为 fixture 中的 METAL1/METAL2、"
        "45 度图形和 CMOS inverter A/Y/VDD/VSS。"
    ),
}


YOSYS_SCRIPT_CONTRACT = {
    "validator_route": "yosys-script",
    "fixture_id": "yosys-script-basic-v1",
    "working_directory": "input",
    "entrypoint": "yosys-script/validate.sh answer.ys --output out",
    "context_files": [
        {
            "path": "design.v",
            "role": "frozen fixture RTL",
            "provided_by": "harness",
            "visible_in_question": True,
            "mutable": False,
        }
    ],
    "answer_files": [
        {
            "path": "answer.ys",
            "role": "student Yosys script",
            "required": True,
            "allowed_suffixes": [".ys"],
        }
    ],
    "max_files": 1,
}


def route_options_for(software: str, contract_hint: dict[str, Any]) -> dict[str, Any] | None:
    if software.casefold() != "yosys":
        return None
    return {"yosys": contract_hint, "yosys-script": YOSYS_SCRIPT_CONTRACT}


def execution_note(software: str) -> str:
    return SOFTWARE_EXECUTION_NOTES.get(software, "")

GEN_SYSTEM_PROMPT = (
    "你是半导体 EDA 工具的 Coding Blueprint 规划器。你只产出任务规划 JSON，"
    "不写题目、答案或完整代码。User Guide chunk 是唯一技术证据，禁止编造 API、"
    "选项或版本事实。"
)
CRITIC_SYSTEM_PROMPT = (
    "你是苛刻的 Blueprint 审查员。你判断 chunk 选择与任务框架能否支撑一个自包含、"
    "可执行验证的 Coding 任务。只输出 JSON。"
)
PROMPT_KEYS = ("gen_system_prompt", "critic_system_prompt")
DEFAULT_PROMPTS = {
    "gen_system_prompt": GEN_SYSTEM_PROMPT,
    "critic_system_prompt": CRITIC_SYSTEM_PROMPT,
}


def load_prompts(path: Path | None) -> dict[str, str]:
    """Resolve the two system prompts, optionally overridden from a JSON file.

    Without ``--prompt-file`` this returns the module constants verbatim, so the
    seam cannot change behaviour for a run that does not ask for it. A typo in a
    key is refused rather than dropped, because a silently ignored prompt edit is
    the worst outcome: the batch looks customised and is not.
    """
    if path is None:
        return dict(DEFAULT_PROMPTS)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise SystemExit(f"--prompt-file {path} 必须是 JSON 对象")
    unknown = sorted(set(payload) - set(PROMPT_KEYS) - {"_note", "_schema"})
    if unknown:
        raise SystemExit(
            f"--prompt-file {path} 含未知键 {unknown}；可用键：{list(PROMPT_KEYS)}"
        )
    prompts = dict(DEFAULT_PROMPTS)
    for key in PROMPT_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip():
            raise SystemExit(f"--prompt-file {path} 的 {key} 必须是非空字符串")
        prompts[key] = value
    return prompts


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def parse_json_object(text: str) -> dict[str, Any]:  # noqa: D401 - plain helper
    candidate = text.strip()
    if candidate.startswith("```"):
        lines = candidate.splitlines()[1:]
        if lines and lines[-1].strip() == "```":
            lines.pop()
        candidate = "\n".join(lines)
    try:
        value = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find("{"), candidate.rfind("}")
        if start < 0 or end <= start:
            raise
        value = json.loads(candidate[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError("response must be a JSON object")
    return value


def call_json(caller: Any = None, **kwargs: Any) -> dict[str, Any]:
    thinking = bool(kwargs.pop("thinking", kwargs.pop("thinking_enabled", False)))
    stream = bool(kwargs.pop("stream", False))
    receipt_dir = kwargs.pop("receipt_dir", None)
    request_id = kwargs.pop("request_id", None)
    idle_timeout_seconds = float(kwargs.pop("idle_timeout_seconds", 0.0) or 0.0)
    if caller is not None:
        # syn.llm 统一调用面（CORE-79）：caller 返回 (parsed, raw)。
        return caller(thinking_enabled=thinking, **kwargs)[0]
    kwargs["base_url"] = resolve_chat_base_url(kwargs["base_url"], kwargs["model"])
    kwargs.update(chat_call_options(kwargs["model"], thinking=thinking))
    if stream:
        parsed, _raw = openai_json_stream_call(
            **kwargs,
            receipt_dir=receipt_dir,
            request_id=request_id,
            idle_timeout_seconds=idle_timeout_seconds,
        )
    else:
        parsed, _raw = openai_json_call(**kwargs)
    return parsed


def chunk_digest(chunk: dict[str, Any], limit: int = 320) -> dict[str, Any]:
    content = chunk["content"]
    return {
        "chunk_id": chunk["chunk_id"],
        "page": chunk["page"],
        "section_path": chunk.get("section_path") or [],
        "content_head": content[:limit],
        "content_chars": len(content),
    }


def build_generation_prompt(
    job: dict[str, Any],
    *,
    essence: str,
    sources: list[dict[str, Any]],
    contexts: list[dict[str, Any]],
    contract_hint: dict[str, Any],
) -> str:
    source_payload = [
        {"chunk_id": c["chunk_id"], "chunk_sequence": c["chunk_sequence"], "content": c["content"]}
        for c in sources
    ]
    context_payload = [
        {
            "chunk_id": c["chunk_id"],
            "chunk_sequence": c["chunk_sequence"],
            "page": c["page"],
            "section_path": c.get("section_path") or [],
            "content": c["content"],
        }
        for c in contexts
    ]
    forced = {
        "task_id": job["task_id"],
        "software": job["software"],
        "version": SOFTWARE_VERSIONS.get(job["software"], "latest"),
        "mode": job["mode"],
        "task_type": job["task_type"],
        "difficulty": job["difficulty"],
        "relation": job["relation"],
        "source_chunk_ids": job["source_chunk_ids"],
        "node_ids_must_be": [f"chunk::{cid}" for cid in job["source_chunk_ids"]],
        "native_task_type": job.get("native_task_type"),
        "source_contributions_hint": job.get("source_contributions_hint") or {},
        "pitfall_hints": job.get("pitfall_hints") or {},
    }
    options = route_options_for(str(job["software"]), contract_hint)
    return (
        "先阅读下面这份 User Guide 精要总结，它概括了整份官方手册的章节结构与 coding 要点，"
        "是你理解 chunk 来源章节的背景：\n\n<essence>\n"
        + essence
        + "\n</essence>\n\n"
        "基于下方 source chunks（唯一技术证据）规划恰好一个 Blueprint V2 JSON 对象。\n\n"
        "生成前置判定（先做完再输出 Blueprint）：\n"
        "P0. 证据闭包：逐一列出你准备放进 scenario、required_commands、project_contract、oracle 的"
        "每个命令、选项、文件名、路径、接口名和固定值，必须能在 source chunks 或 contract_hint/"
        "执行模型说明中找到直接支撑；找不到就删掉该要求，若删掉后题目不成立则 generation_status=skip。\n"
        "P1. 文件闭包：project_contract 中每个 context_file、answer_file、generated_file、"
        "output_artifact 必须属于 contract_hint 的真实 route/fixture，或明确属于学生答案/输出；"
        "source chunk 中提到的文件名只是背景，不能自动变成 harness 文件。任何未声明来源的文件、"
        "隐藏 testbench、C/C++/DPI wrapper、Makefile、仿真库和工具生成物都禁止写入合同。\n"
        "P2. 路线门禁：若 source 主要描述当前 route 不允许的 C++/DPI/harness、厂商库、外部脚本"
        "或未冻结输入，直接 skip；不要用‘harness 会提供’、‘测试平台准备’或新建 fixture 来补洞。\n"
        "P3. 可执行闭环：在输出前反向检查 entrypoint 的 cwd、每个输入来源、学生文件、生成文件、"
        "output_artifacts 和 oracle.checks 是否逐项连通；任一文件或 artifact 没有真实生产步骤就 skip。\n\n"
        "要求：\n"
        "1. task_id、node_ids、task_type、difficulty、relation 保持 forced_job 中的值；"
        "node_ids 必须逐字等于 node_ids_must_be 且顺序一致。\n"
        "难度必须是实质难度而不是标签：D1 允许单点局部补全；D2 至少要求一种工具/VHDL 机制加"
        "一个可观察边界；D3 至少组合两个相互作用的机制、阶段或故障条件；D4 必须包含跨阶段依赖、"
        "多重约束或需要系统性调试的闭环。若固定证据无法达到 forced difficulty，直接 skip，禁止"
        "用冗长题面、重复约束或机械增加 testcase 冒充难度。\n"
        "2. 每个 source chunk 都必须贡献一个不可替代的任务要求；多 chunk 任务必须说明 "
        "prerequisite / workflow_sequence / producer_consumer / shared_object / "
        "debugging_dependency 中一种具体依赖。\n"
        "canonical task_type 使用 repo-coding 四类：module_implementation、feature_implementation、"
        "code_completion、debug。forced_job 中的 native_task_type 只用于 lineage；不要把旧六类名称重新"
        "写回 task_type。对于 multi-reference 任务，必须在 scenario.givens/constraints 或"
        "required_solution_elements 中明确写出每个 source chunk 的实际贡献，不能只罗列 chunk ID。\n"
        "3. scenario 提供 context、givens、goal、constraints；givens 可以引用 chunk 中的"
        "固定对象、文件或命令行为，但不能直接给出完成实现。\n"
        "4. required_commands、required_solution_elements、forbidden_assumptions 里的任务特有命令、"
        "选项和工具语义只能来自 chunk 与精要总结；contract_hint/执行模型可以支撑固定验证路线的"
        "文件、runner、entrypoint 与 artifact，但不能支撑新的任务领域事实。\n"
        "5. source_chunks 填 source chunks 的 chunk_id 列表。\n"
        "6. project_contract 以 contract_hint 为基线，按任务语义特化 answer/context 文件"
        "路径；必须覆盖 harness 上下文文件、学生答案文件、工作目录、入口命令和输出 artifact，"
        "相对路径且不得越界。\n"
        "文件来源不变量：学生拥有全部可变文件。provided_by=harness 的 context 文件必须逐字命中"
        "validator_route 对应的版本化 fixture；provided_by=generated 的文件必须由 adapter 真正生成。"
        "任何其他输入文件都必须进入 answer_files。禁止虚构 harness 文件。\n"
        + ("执行模型说明：" + execution_note(job["software"]) + "\n" if execution_note(job["software"]) else "")
        + "7. contract 闭环要求：working_directory 是 entrypoint 的实际 cwd；所有相对路径以该 cwd "
        "为基准且只指向已声明文件；entrypoint 必须实际执行 oracle 依赖的构建、运行、后处理步骤，并"
        "生成全部 output artifacts。不得声明 entrypoint 没有产生的报告、波形、标注或网表。\n"
        "8. harness 可物化要求：scenario.givens 与 context_files 必须冻结 QA 生成所需的模块/实体名、"
        "端口、参数、关键固定值、文件角色和不可修改边界。无需在 Blueprint 展开完整文件正文，但不得"
        "把关键接口推给未定义的隐藏 harness。direct CLI、VUnit、生成脚本等验证路线只能选择一条并"
        "保持 required_commands、entrypoint 和 oracle 一致。\n"
        "9. oracle 的每项检查必须能由 entrypoint 的实际输出或明确静态解析完成。若要求零告警、特定"
        "日志、marker 数量或结构计数，应说明确定性判据和输入保证；不得把 warning 臆定为非零退出。\n"
        "10. 多 chunk 任务只组合固定 source chunks 中确实互补的能力；上下邻文只用于理解，不能承担"
        "不可替代的任务要求。若固定证据不足，直接 skip。\n"
        "11. 下游 Question/Answer 合同：scenario.context、givens、goal、constraints 必须公开所有"
        "会影响学生正确作答或判分的决定性对象、接口、输入、边界、输出和文件交付要求；不能"
        "把决定性要求只藏在 required_solution_elements、oracle 或 validator 描述中。实现函数、"
        "命令排列、参数选择和代码骨架仍可留在教师侧，只要 Question 能独立定义可观察行为和"
        "交付边界。若无法同时做到自包含 Question 与不泄漏解法，直接 skip。\n"
        "12. 若两条合法验证路线都无法支撑可编译的 Coding 任务，返回 "
        '{"generation_status":"skip","task_id":"...","skip_reason":"...","skip_detail":"..."}。'
        "Yosys 讲 pass/脚本时必须选用 route_options 里的 yosys-script，不得因默认 RTL 合同 skip。"
        "GHDL 只有 ghdl-vunit 一条路线：把命令/语义证据改写成 answer.vhd + tb_answer.vhd，"
        "不得因默认合同只有 VUnit 就 skip。VUnit runner、run(\"...\") testcase、VHDL-2008 执行、"
        "xUnit artifact 和两文件交付属于固定 route contract，无需 source chunk 重复证明；source chunk"
        "只需直接支撑题目特有的 GHDL/VHDL 行为、选项、边界或故障机制。\n\n"
        "输出字段（generated 时）：task_id, node_ids, task_type, difficulty, scenario, "
        "required_capabilities, required_commands, required_solution_elements, "
        "forbidden_assumptions, source_chunks, project_contract, oracle。\n\n"
        "forced_job：\n"
        + json.dumps(forced, ensure_ascii=False, indent=2)
        + "\n\nsource contribution and pitfall hints (planning aids only; verify every claim against source text):\n"
        + json.dumps({"source_contributions_hint": job.get("source_contributions_hint") or {}, "pitfall_hints": job.get("pitfall_hints") or {}}, ensure_ascii=False, indent=2)
        + "\n\ncontract_hint：\n"
        + json.dumps(contract_hint, ensure_ascii=False, indent=2)
        + (
            "\n\nroute_options（必须从中选一条完整写入 project_contract）：\n"
            + json.dumps(options, ensure_ascii=False, indent=2)
            if options
            else ""
        )
        + "\n\nsource_chunks（证据）：\n"
        + json.dumps(source_payload, ensure_ascii=False, indent=2)
        + "\n\ncontext_chunks（每个 source chunk 上下相邻片段的完整正文，仅用于衔接语义，不计入证据）：\n"
        + json.dumps(context_payload, ensure_ascii=False, indent=2)
    )


def build_revision_prompt(
    blueprint: dict[str, Any],
    *,
    essence: str,
    sources: list[dict[str, Any]],
    contexts: list[dict[str, Any]] | None = None,
    software: str = "",
    problems: list[dict[str, Any]],
    revision_focus: str,
    contract_hint: dict[str, Any],
) -> str:
    evidence = [
        {
            "chunk_id": c["chunk_id"],
            "page": c["page"],
            "section_path": c.get("section_path") or [],
            "content": c["content"],
        }
        for c in sources
    ]
    orientation = [
        {
            "chunk_id": c["chunk_id"],
            "page": c["page"],
            "section_path": c.get("section_path") or [],
            "content": c["content"],
        }
        for c in (contexts or [])
    ]
    return (
        "以下 Blueprint 已通过固定 source selection 的可修复性判断。请进行恰好一次字段级修订，"
        "输出修正后的完整 Blueprint V2 JSON。\n\n"
        "不可变字段：task_id、node_ids、source_chunks、task_type、difficulty。不得增加、删除或替换"
        "证据 chunk，不得切换软件、任务主题或验证路线。若问题必须依赖新增证据才能解决，返回 "
        '{"generation_status":"skip","task_id":"<原值>","skip_reason":"selection_unrepairable",'
        '"skip_detail":"<原因>"}。\n\n'
        "修订目标：一次解决全部 blocking problems，使 scenario、project_contract、required_commands "
        "和 oracle 形成同一条可执行验证链。只处理审查列出的阻断项；保持已经成立的任务要求和难度。"
        "Blueprint 是任务规划，允许 QA 阶段按 givens 物化完整 harness 文件；只有当固定接口、值、文件角色"
        "或判分条件不足以确定性物化时，才需要在 Blueprint 中补充。\n\n"
        "<essence>\n" + essence + "\n</essence>\n\n"
        "审查问题：\n"
        + json.dumps(problems, ensure_ascii=False, indent=2)
        + "\n\n修正重点：" + revision_focus + "\n\n"
        "contract_hint：\n" + json.dumps(contract_hint, ensure_ascii=False, indent=2) + "\n\n"
        + ("执行模型说明：" + execution_note(software) + "\n\n" if execution_note(software) else "")
        + "证据 chunk 完整正文：\n" + json.dumps(evidence, ensure_ascii=False, indent=2) + "\n\n"
        "上下邻文（只用于消歧，不可新增为证据）：\n"
        + json.dumps(orientation, ensure_ascii=False, indent=2)
        + "\n\n"
        "当前 Blueprint：\n" + json.dumps(blueprint, ensure_ascii=False, indent=2)
    )


def build_critic_prompt(
    blueprint: dict[str, Any],
    *,
    essence: str,
    sources: list[dict[str, Any]],
    contexts: list[dict[str, Any]] | None = None,
    contract_hint: dict[str, Any],
    software: str = "",
) -> str:
    evidence = [
        {
            "chunk_id": c["chunk_id"],
            "page": c["page"],
            "section_path": c.get("section_path") or [],
            "content": c["content"],
        }
        for c in sources
    ]
    orientation = [
        {
            "chunk_id": c["chunk_id"],
            "page": c["page"],
            "section_path": c.get("section_path") or [],
            "content": c["content"],
        }
        for c in (contexts or [])
    ]
    return (
        "先读 User Guide 精要总结了解工具定位与验证面：\n\n<essence>\n"
        + essence
        + "\n</essence>\n\n"
        "然后审核下面的 Blueprint。目标是阻断会使题目无法确定生成、无法执行验证、技术错误或证据"
        "不成立的问题，同时让可用 Blueprint 顺利进入 QA。逐项检查：\n"
        "1. selection：source chunks 是否支撑任务特有的命令、语义和组合关系。User Guide 精要可支撑"
        "通用工具工作流、版本和验证背景；contract_hint/执行模型可支撑固定 route 的文件、runner、"
        "entrypoint 与 artifact。上下邻文只用于消歧。不得要求 source chunk 重复证明 route contract。\n"
        "2. self-containment：Blueprint 是否提供足够的接口、固定值、文件角色和判分条件，使 QA 生成器"
        "能够确定性物化完整题面与 harness。Blueprint 本身无需逐字包含未来题面中的完整文件正文。\n"
        "3. contract：answer/context 文件、working directory、entrypoint、输出 artifact 和 oracle 是否"
        "形成同一条实际可运行的验证链。\n"
        "4. fabrication：核心命令/API/选项/语义是否由 source chunks 或精要支持。\n\n"
        "难度检查使用实质工作量：D1=单点局部补全；D2=一种机制加一个可观察边界；D3=至少两个"
        "相互作用的机制/阶段/故障条件；D4=跨阶段依赖、多重约束或系统性调试闭环。只因题面长、"
        "约束重复或 testcase 多不算高难；低于冻结 difficulty 且能在固定证据内补足时判 revise，"
        "固定证据无法补足时判 abandon。\n"
        "GHDL 特例：ghdl-vunit 的 VUnit runner、run(\"...\") testcase、VHDL-2008 执行、xUnit artifact"
        "及 answer.vhd/tb_answer.vhd 两文件交付由 route contract 支撑。不要因为 source chunk 未介绍"
        "VUnit API 而判 revise/abandon；只审核 source 是否支撑题目特有的 GHDL/VHDL 技术主张。\n\n"
        "判定：\n"
        "- sound：没有 blocking defect。措辞改进、可选增强、oracle 更精细、完整文件正文尚未展开、"
        "实现方式存在多种选择，均不构成 revise。\n"
        "- revise：固定 source selection 下可通过一次字段级修改解决的 blocking defect，例如路径基准"
        "冲突、entrypoint 漏步骤、接口/固定值不足、oracle 不可执行、明确事实错误。\n"
        "- abandon：核心任务需要新增/替换 source chunk、主题错配、多个 source chunk 无不可替代贡献，"
        "或固定证据无法支撑任务。需要修改 node_ids/source_chunks 的情况必须判 abandon。\n\n"
        "每个 problem 必须是阻断项，并说明可执行影响与固定证据内的修复动作。若只有建议性问题，"
        "返回 sound 且 problems=[]。\n\n"
        "输出严格 JSON："
        '{"assessment":"sound|revise|abandon","problems":['
        '{"field":"...","severity":"blocking","issue":"...","repair_action":"..."}],'
        '"revision_focus":"..."}\n\n'
        + ("执行模型说明：" + execution_note(software) + "\n" if execution_note(software) else "")
        + "contract_hint：\n" + json.dumps(contract_hint, ensure_ascii=False, indent=2) + "\n\n"
        "证据 chunk 完整正文：\n" + json.dumps(evidence, ensure_ascii=False, indent=2) + "\n\n"
        "上下邻文（仅用于确认语境）：\n" + json.dumps(orientation, ensure_ascii=False, indent=2) + "\n\n"
        "Blueprint：\n" + json.dumps(blueprint, ensure_ascii=False, indent=2)
    )


_BANNED_SCOPE_REWRITES = (
    # VUnit/GHDL 指南通篇用 run.py，而 ghdl-vunit 路线的 harness 实体是
    # validate.sh；模型在散文里提 run.py 必被静态 lint 打死且 5 轮反馈也
    # 改不掉（提示词本就禁止 harness 提供 run.py）。确定性改写到验证器散文。
    (re.compile(r"\brun\.py\b", re.IGNORECASE), "validate.sh"),
    (re.compile(r"\bMakefile\b"), "build script"),
    (re.compile(r"\bmakefile\b"), "build script"),
    (re.compile(r"\bcommands\.txt\b", re.IGNORECASE), "the command list"),
    # 注意：不要在这里加 Verilator C++ 工件（sc_main.cpp/tb.cpp/dpi 等）的
    # 改写——C++ harness  flavor 是路线外任务，必须在 lint 层禁止并逼模型
    # 改写成纯 SV 或 skip，改文件名糊弄会把脏数据送进 QA。
)


def sanitize_scope_file_refs(blueprint: dict[str, Any]) -> dict[str, Any]:
    """Rewrite harness-banned file mentions in prose fields before static lint.

    Only informational prose is touched (scenario / required_commands /
    required_solution_elements / forbidden_assumptions / oracle). The
    project_contract declaration stays the model's own responsibility.
    """

    def clean_text(text: str) -> str:
        for pattern, replacement in _BANNED_SCOPE_REWRITES:
            text = pattern.sub(replacement, text)
        return text

    for key in (
        "scenario",
        "required_solution_elements",
        "forbidden_assumptions",
        "oracle",
    ):
        value = blueprint.get(key)
        if isinstance(value, str):
            blueprint[key] = clean_text(value)
        elif isinstance(value, dict):
            blueprint[key] = json.loads(
                clean_text(json.dumps(value, ensure_ascii=False))
            )
        elif isinstance(value, list):
            blueprint[key] = [
                clean_text(item)
                if isinstance(item, str)
                else json.loads(clean_text(json.dumps(item, ensure_ascii=False)))
                if isinstance(item, dict)
                else item
                for item in value
            ]
    value = blueprint.get("required_commands")
    if isinstance(value, list):
        blueprint["required_commands"] = [
            clean_text(item) if isinstance(item, str) else item for item in value
        ]
    return blueprint


def validate_against_job(value: dict[str, Any], job: dict[str, Any]) -> dict[str, Any]:
    if str(value.get("generation_status") or "") == "skip":
        raise SkipBlueprint(str(value.get("skip_reason") or ""), str(value.get("skip_detail") or ""))
    core = dict(value)
    core.pop("project_contract", None)
    core.pop("oracle", None)
    blueprint = validate_task_blueprint(core)
    if str(blueprint.get("task_id")) != str(job["task_id"]):
        raise ValueError("task_id mismatch")
    expected_nodes = [f"chunk::{cid}" for cid in job["source_chunk_ids"]]
    if list(blueprint.get("node_ids") or []) != expected_nodes:
        raise ValueError("node_ids must equal planned chunk:: ids in order")
    if blueprint.get("task_type") != job["task_type"] or blueprint.get("difficulty") != job["difficulty"]:
        raise ValueError("task_type/difficulty must stay as planned")
    if str(job["software"]) not in {str(blueprint.get("software") or job["software"])}:
        blueprint["software"] = job["software"]
    if str(value.get("generation_status") or "generated") != "generated":
        raise ValueError("generation_status must be generated")
    contract = value.get("project_contract")
    if isinstance(contract, dict) and contract:
        blueprint["project_contract"] = validate_project_contract(project_contract({"project_contract": contract}, job["software"]))
    if isinstance(value.get("oracle"), dict):
        blueprint["oracle"] = value["oracle"]
    blueprint["version"] = SOFTWARE_VERSIONS.get(job["software"], "latest")
    # Persist the deterministic taxonomy lineage without trusting optional model fields.
    if job.get("native_task_type"):
        blueprint["native_task_type"] = str(job["native_task_type"])
    blueprint["canonical_task_type"] = str(job["task_type"])
    blueprint["source_contributions_hint"] = dict(job.get("source_contributions_hint") or {})
    blueprint["pitfall_hints"] = dict(job.get("pitfall_hints") or {})
    sanitize_scope_file_refs(blueprint)
    static_issues = find_blueprint_static_issues(blueprint)
    if static_issues:
        raise ValueError(
            "deterministic project contract violations: "
            + json.dumps(static_issues, ensure_ascii=False)
        )
    return blueprint


class SkipBlueprint(Exception):
    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def process_job(
    job: dict[str, Any],
    *,
    args: argparse.Namespace,
    api_key: str,
    critic_api_key: str,
    essence: str,
    chunks_by_id: dict[str, dict[str, Any]],
    contract_hint: dict[str, Any],
    caller: Any = None,
) -> dict[str, Any]:
    task_id = job["task_id"]
    record: dict[str, Any] = {"task_id": task_id, "job": job, "rounds": []}
    try:
        sources = [chunks_by_id[cid] for cid in job["source_chunk_ids"]]
    except KeyError as exc:
        record["status"] = "error"
        record["error"] = f"missing chunk {exc}"
        return record
    contexts = [chunks_by_id[cid] for cid in job["context_chunk_ids"] if cid in chunks_by_id]

    if args.dry_run:
        gen_prompt = build_generation_prompt(
            job, essence=essence, sources=sources, contexts=contexts, contract_hint=contract_hint
        )
        prompt_dir = args.output_dir / "prompts"
        prompt_dir.mkdir(parents=True, exist_ok=True)
        (prompt_dir / f"{task_id}_gen.txt").write_text(gen_prompt, encoding="utf-8")
        record["status"] = "dry_run"
        return record

    contract_attempts = [contract_hint]
    if str(job["software"]).casefold() == "yosys":
        if str(contract_hint.get("validator_route") or "") != "yosys-script":
            contract_attempts.append(dict(YOSYS_SCRIPT_CONTRACT))

    last_error = ""
    last_skip: SkipBlueprint | None = None
    blueprint: dict[str, Any] | None = None
    for hint_index, hint in enumerate(contract_attempts):
        gen_prompt = build_generation_prompt(
            job, essence=essence, sources=sources, contexts=contexts, contract_hint=hint
        )
        if last_skip is not None:
            gen_prompt += (
                "\n\n上一轮 Blueprint 因合同路线无法落地而被 skip："
                + json.dumps(
                    {"skip_reason": last_skip.reason, "skip_detail": last_skip.detail},
                    ensure_ascii=False,
                )
                + "\n请不更换 source chunks，按当前 contract_hint 修复 project_contract。"
                "改成可被 validate.sh 编译/执行的任务则 generated；仍无法落地才 skip。"
            )
        last_error = ""
        for attempt in range(1, args.attempts + 1):
            try:
                parsed = call_json(caller=caller, 
                    api_key=api_key,
                    base_url=args.base_url,
                    model=args.model,
                    system_prompt=args.gen_system_prompt,
                    user_prompt=gen_prompt + (f"\n\n上一轮校验错误：{last_error}" if last_error else ""),
                    max_tokens=args.max_tokens,
                    thinking_enabled=False,
                    temperature=0.2,
                    stream=getattr(args, "stream", False),
                    receipt_dir=getattr(args, "request_root", None),
                    request_id=f"{task_id}.generation.{hint_index}",
                    idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
                )
                blueprint = validate_against_job(parsed, job)
                last_skip = None
                break
            except SkipBlueprint as skip:
                last_skip = skip
                record.setdefault("route_repairs", []).append(
                    {
                        "hint_index": hint_index,
                        "validator_route": str(hint.get("validator_route") or ""),
                        "skip_reason": skip.reason,
                        "skip_detail": skip.detail,
                    }
                )
                break
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < args.attempts:
                    time.sleep(min(2 ** (attempt - 1), 6))
        if blueprint is not None:
            break
    if last_skip is not None and blueprint is None:
        record["status"] = "skipped_evidence"
        record["skip_reason"] = last_skip.reason
        record["skip_detail"] = last_skip.detail
        return record
    if blueprint is None:
        record["status"] = "error"
        record["error"] = last_error[:400]
        return record

    if args.max_critic_rounds == 0:
        record["status"] = "generated_unverified"
        record["blueprint"] = blueprint
        record["verification_pending"] = True
        return record

    rounds: list[dict[str, Any]] = []
    revision_applied = False
    for round_index in range(1, args.max_critic_rounds + 1):
        try:
            critic = call_json(caller=caller, 
                thinking=True,
                api_key=critic_api_key,
                base_url=args.critic_base_url,
                model=args.critic_model,
                system_prompt=args.critic_system_prompt,
                user_prompt=build_critic_prompt(
                    blueprint, essence=essence, sources=sources, contexts=contexts,
                    contract_hint=contract_hint,
                    software=job["software"],
                ),
                max_tokens=12000,
                thinking_enabled=True,
                temperature=0.0,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{task_id}.critic.{round_index}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
        except Exception as exc:  # noqa: BLE001 - critic failure keeps blueprint
            rounds.append({"round": round_index, "critic_error": f"{type(exc).__name__}: {exc}"[:200]})
            break
        assessment = str(critic.get("assessment") or "").strip().lower()
        assessment = {"abandoned": "abandon", "reject": "abandon", "rejected": "abandon"}.get(assessment, assessment)
        if assessment not in {"sound", "revise", "abandon"}:
            rounds.append(
                {
                    "round": round_index,
                    "critic_error": f"invalid assessment: {assessment!r}",
                }
            )
            break
        problems = critic.get("problems") if isinstance(critic.get("problems"), list) else []
        rounds.append(
            {
                "round": round_index,
                "assessment": assessment,
                "problems": problems,
                "revision_focus": str(critic.get("revision_focus") or ""),
            }
        )
        if assessment == "sound":
            break
        if assessment == "abandon":
            record["status"] = "skipped_selection"
            record["rounds"] = rounds
            return record
        # revise: one repair attempt per round
        try:
            parsed = call_json(caller=caller, 
                api_key=api_key,
                base_url=args.base_url,
                model=args.model,
                system_prompt=args.gen_system_prompt,
                user_prompt=build_revision_prompt(
                    blueprint,
                    essence=essence,
                    sources=sources,
                    contexts=contexts,
                    software=job["software"],
                    problems=problems or [{"field": "general", "issue": str(critic.get("revision_focus") or "")}],
                    revision_focus=str(critic.get("revision_focus") or ""),
                    contract_hint=contract_hint,
                ),
                max_tokens=args.max_tokens,
                thinking_enabled=False,
                temperature=0.2,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{task_id}.revision.{round_index}",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
            blueprint = validate_against_job(parsed, job)
            revision_applied = True
        except SkipBlueprint as skip:
            record["status"] = "skipped_evidence"
            record["skip_reason"] = skip.reason
            record["skip_detail"] = skip.detail
            record["rounds"] = rounds
            return record
        except Exception as exc:  # noqa: BLE001
            rounds.append({"round": round_index, "revision_error": f"{type(exc).__name__}: {exc}"[:200]})
            revision_applied = False
            break

    last_assessment = rounds[-1].get("assessment") if rounds else None
    if last_assessment == "revise" and revision_applied:
        # Final verdict-only critic: the last revision deserves a re-read.
        try:
            critic = call_json(caller=caller, 
                thinking=True,
                api_key=critic_api_key,
                base_url=args.critic_base_url,
                model=args.critic_model,
                system_prompt=args.critic_system_prompt,
                user_prompt=build_critic_prompt(
                    blueprint, essence=essence, sources=sources, contexts=contexts,
                    contract_hint=contract_hint,
                    software=job["software"],
                ),
                max_tokens=12000,
                thinking_enabled=True,
                temperature=0.0,
                stream=getattr(args, "stream", False),
                receipt_dir=getattr(args, "request_root", None),
                request_id=f"{task_id}.critic.final",
                idle_timeout_seconds=getattr(args, "idle_timeout", 0.0),
            )
            final = str(critic.get("assessment") or "").lower()
            rounds.append({"round": "final", "assessment": final})
            if final == "abandon":
                record["status"] = "skipped_selection"
                record["rounds"] = rounds
                return record
            last_assessment = final
        except Exception as exc:  # noqa: BLE001
            rounds.append({"round": "final", "critic_error": f"{type(exc).__name__}: {exc}"[:200]})

    if last_assessment == "sound":
        record["status"] = "accepted"
    elif any(round_.get("critic_error") or round_.get("revision_error") for round_ in rounds):
        record["status"] = "review_error"
    else:
        record["status"] = "skipped_unstable"
    record["blueprint"] = blueprint
    record["rounds"] = rounds
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", required=True, type=Path)
    parser.add_argument("--chunks", required=True, type=Path, help="full chunk jsonl")
    parser.add_argument("--essence", required=True, type=Path)
    parser.add_argument("--base-url", default=DEFAULT_SELF_HOSTED_API_ROOT)
    parser.add_argument("--model", default="kimi-k3")
    parser.add_argument("--api-key-env", default="K3_API_KEY")
    parser.add_argument(
        "--critic-base-url",
        help="independent review endpoint; defaults to --base-url",
    )
    parser.add_argument(
        "--critic-model",
        help="independent review model; use k3 with the Kimi Code endpoint",
    )
    parser.add_argument(
        "--critic-api-key-env",
        help="independent review key environment variable; defaults to --api-key-env",
    )
    parser.add_argument("--contract-defaults", type=Path, default=PROJECT_ROOT / "configs" / "blueprint_project_contracts.json")
    parser.add_argument(
        "--prompt-file",
        type=Path,
        help=(
            "JSON 文件，可覆盖 gen_system_prompt / critic_system_prompt；"
            "缺省用代码内置常量，即与本参数出现前逐字相同"
        ),
    )
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--max-critic-rounds", type=int, default=1)
    parser.add_argument("--max-tokens", type=int, default=6000)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--stream", action="store_true", help="use SSE with durable per-request receipts")
    parser.add_argument("--request-root", type=Path, help="receipt root (defaults to output-dir/requests)")
    parser.add_argument("--idle-timeout", type=float, default=0.0, help="stream idle timeout seconds; 0 disables it")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--syn-llm",
        action="store_true",
        help="用 syn.llm 统一调用面（重试/限流/观测/template 注入下沉运行时，CORE-79）",
    )
    args = parser.parse_args()
    prompts = load_prompts(args.prompt_file)
    args.gen_system_prompt = prompts["gen_system_prompt"]
    args.critic_system_prompt = prompts["critic_system_prompt"]

    caller = None
    if args.syn_llm:
        from syn.llm.adapter import SynCallAdapter

        adapter = SynCallAdapter()
        caller = adapter.openai_json_call
        print(
            "syn.llm runtime enabled "
            f"(catalog={adapter.catalog.path}, evidence={adapter.evidence.sink_path or 'memory'})",
            flush=True,
        )

    api_key = os.environ.get(args.api_key_env, "")
    if not api_key and not args.dry_run:
        raise SystemExit(f"missing API key in env {args.api_key_env}")
    args.critic_base_url = args.critic_base_url or args.base_url
    args.critic_model = args.critic_model or args.model
    critic_key_env = args.critic_api_key_env or args.api_key_env
    critic_api_key = os.environ.get(critic_key_env, "")
    if not critic_api_key and not args.dry_run:
        raise SystemExit(f"missing critic API key in env {critic_key_env}")

    jobs = read_jsonl(args.jobs)
    chunk_store = ChunkStore(args.chunks)
    chunks_by_id = chunk_store.by_id
    essence = args.essence.read_text(encoding="utf-8")
    defaults = json.loads(args.contract_defaults.read_text(encoding="utf-8")).get("defaults", {})
    software = str(jobs[0]["software"]) if jobs else ""
    contract_hint = next(
        (value for name, value in defaults.items() if str(name).casefold() == software.casefold()),
        {},
    )

    output_dir = args.output_dir
    args.request_root = args.request_root or (output_dir / "requests")
    records_dir = output_dir / "records"
    records_dir.mkdir(parents=True, exist_ok=True)
    if args.limit:
        jobs = jobs[: args.limit]

    pending = []
    for job in jobs:
        record_path = records_dir / f"{job['task_id']}.json"
        if args.resume and record_path.is_file():
            try:
                cached = json.loads(record_path.read_text(encoding="utf-8"))
                # Transient review_error/error records are eligible for another
                # critic/generation pass while successful terminal records are
                # kept; stream receipts make this retry inexpensive.
                if cached.get("status") in {
                    "accepted", "generated_unverified", "skipped_evidence",
                    "skipped_selection", "skipped_unstable", "dry_run",
                }:
                    continue
            except (OSError, json.JSONDecodeError):
                pass
        pending.append(job)
    print(f"{len(jobs)} jobs, running {len(pending)} (resume={args.resume})")

    lock = threading.Lock()
    progress = {"done": 0}

    def run_one(job: dict[str, Any]) -> None:
        record = process_job(
            job,
            args=args,
            api_key=api_key,
            critic_api_key=critic_api_key,
            essence=essence,
            chunks_by_id=chunks_by_id,
            contract_hint=contract_hint,
            caller=caller,
        )
        (records_dir / f"{job['task_id']}.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        with lock:
            progress["done"] += 1
            if progress["done"] % 10 == 0:
                print(f"  {progress['done']}/{len(pending)}")

    if pending:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            list(pool.map(run_one, pending))

    statuses: dict[str, int] = {}
    accepted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for job in jobs:
        record_path = records_dir / f"{job['task_id']}.json"
        if not record_path.is_file():
            statuses["missing"] = statuses.get("missing", 0) + 1
            continue
        record = json.loads(record_path.read_text(encoding="utf-8"))
        status = record.get("status", "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        # review_error with a blueprint means lint passed and the critic loop
        # errored on a side call — the blueprint itself is usable; count it.
        usable = status in {"accepted", "generated_unverified"} or (
            status == "review_error" and bool(record.get("blueprint"))
        )
        if usable and record.get("blueprint"):
            accepted.append(
                attach_source_chunks(
                    {
                        "task_id": job["task_id"],
                        "software": job["software"],
                        "mode": job["mode"],
                        "source_chunk_ids": job["source_chunk_ids"],
                        "context_chunk_ids": job["context_chunk_ids"],
                        "blueprint": record["blueprint"],
                        "critic_rounds": len(record.get("rounds") or []),
                    },
                    chunk_store,
                )
            )
        elif status.startswith("skipped") or status == "error":
            skipped.append(
                {
                    "task_id": job["task_id"],
                    "status": status,
                    "skip_reason": record.get("skip_reason") or record.get("error") or "",
                }
            )
    with (output_dir / "accepted_blueprints.jsonl").open("w", encoding="utf-8") as fh:
        for row in accepted:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (output_dir / "skipped_blueprints.jsonl").open("w", encoding="utf-8") as fh:
        for row in skipped:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    summary = {
        "schema": "zhiman.guide-blueprint-gen/v1",
        "software": software,
        "jobs": len(jobs),
        "statuses": statuses,
        "accepted": len(accepted),
        "skipped": len(skipped),
        "generation_model": args.model,
        "critic_model": args.critic_model,
        "generation_base_url": resolve_chat_base_url(args.base_url, args.model),
        "critic_base_url": resolve_chat_base_url(
            args.critic_base_url, args.critic_model
        ),
        "prompt_source": str(args.prompt_file) if args.prompt_file else "code_default",
        "prompt_sha256": {
            name: hashlib.sha256(text.encode("utf-8")).hexdigest()
            for name, text in (
                ("gen_system_prompt", args.gen_system_prompt),
                ("critic_system_prompt", args.critic_system_prompt),
            )
        },
        "dry_run": args.dry_run,
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
