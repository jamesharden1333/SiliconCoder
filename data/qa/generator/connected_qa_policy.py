"""Prompts and deterministic validation for self-contained connected QA."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

from contracts.self_containment import (
    find_self_containment_issues,
    find_source_binding_issues,
    format_self_containment_issues,
    format_source_binding_issues,
)


REASONING_REQUIRED_INSTRUCTIONS = {
    False: (
        "生成不需要推理的 QA：答案可由材料中的明确事实直接提取、归纳或解释；"
        "不得为了显得复杂而加入计算、诊断、因果推导或多步骤任务。"
    ),
    True: (
        "生成需要推理的 QA：答案必须经过计算、诊断、约束传播、因果推导或具有真实依赖的"
        "多步骤分析才能得到。材料必须完整提供所需关系、条件、公式、数值或机制；"
        "不能把多个独立事实罗列在一起冒充推理。"
    ),
}

RELATION_TYPES = {
    "same_object",
    "same_process",
    "causal_dependency",
    "part_whole",
    "method_result",
    "valid_comparison",
}

SKIP_REASONS = {
    "current_leaf_mismatch",
    "insufficient_self_contained_content",
    "source_bound_content",
}


def normalize_evidence_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    # Gate/claim quotes are compared semantically as source substrings, while
    # allowing the model to omit purely presentational TeX wrappers.
    for _ in range(3):
        normalized = re.sub(
            r"\\(?:mathrm|mathbf|mathit|text|operatorname)\s*\{([^{}]*)\}",
            r"\1",
            normalized,
        )
    normalized = normalized.replace("$", "").replace("{", "").replace("}", "")
    normalized = normalized.replace(r"\,", " ").replace(r"\;", " ")
    return "".join(normalized.split()).casefold()


def build_generation_relevance_gate_prompt(
    *,
    leaf: dict[str, Any],
    current: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> str:
    candidates = [
        {
            "chunk_id": item["chunk_id"],
            "rank": index,
            "content": item["content"],
        }
        for index, item in enumerate(evidence, start=1)
    ]
    return (
        "你是技术 QA 生成前的严格相关性、可独立作答性与推理需求门控器。此阶段不生成 QA。\n"
        "第一步：判断 current chunk 与叶子知识路径是否讨论相容的技术对象。宽泛父类可以兼容，"
        "但明显不同的器件、工艺或应用必须 skip，原因是 current_leaf_mismatch。\n"
        "第二步：判断 current 是否能产生脱离原教材仍可理解、可回答的问题。如果其有效信息只是"
        "‘本章介绍什么’、图表目录、公式编号，或必须看未提供的图/表/上下文才能理解，则 skip，"
        "原因是 insufficient_self_contained_content。若 current 虽含图表编号但同时有完整事实，"
        "可以 generate；后续必须把事实直接写清，不能保留编号。\n"
        "随后执行来源遮蔽测试：暂时删除作者、论文/报告身份和引用坐标、标准编号及字段位置、软件和版本、"
        "产品型号、实验样品与演示系统身份。若删除后仍能形成由材料支持的通用机制、公式、方法、"
        "设计原则或工程决策，则继续；若核心答案只能是某文档字段、软件命令、单次实验结果或某系统"
        "报告的数值，则 skip，原因是 source_bound_content。经典方法、算法、模型、测试法和工艺法的"
        "规范名称属于技术概念，不属于必须删除的来源身份：只要方法能脱离首篇论文、作者、特定样品和"
        "专有实现独立定义并迁移使用，就应保留方法名并允许生成其机制、步骤、适用条件或应用问题。"
        "不得因为方法最初来自论文、有规范名称或冠有人名就机械拒绝。仍须拒绝论文独有实现、一次"
        "ablation/benchmark、样品测量值、提升百分比和单次实验结论。不得用模型外部知识补全 QA 事实。\n"
        "第三步：逐个判断 evidence 是否能与 current 自然服务于同一个技术目标。evidence 是可选的："
        "即使一个 evidence 都不可用，只要 current 自身合格，也必须 generate，不得为了多 chunk 而 skip。\n"
        "可用关系只能是：same_object、same_process、causal_dependency、part_whole、"
        "method_result、valid_comparison。必须共享具体技术对象、机制、工艺步骤、因果链或测量定义。"
        "仅共享‘效率、分辨率、性能、测量、结构、材料、器件、可靠性’等词不构成关系。"
        "例如，光学元件的聚焦效率与功率逆变器的电能转换效率不能比较；传感器的输入分辨率与"
        "图像像素分辨率也不能比较。valid_comparison 只允许物理量定义、单位/归一化方式和系统边界"
        "一致，或原文明确建立比较时使用，并必须填写 comparison_basis。\n"
        "如果 evidence 只会引入第二个主题，或者不增加回答所需事实，就不要列入 usable_evidence。"
        "每个可用 evidence 必须给出 current_quote 和 evidence_quote；两者必须是对应 content 中"
        "连续原文，用于证明具体联系。\n"
        "第四步：根据 current 与最终采用的 evidence 的联合信息判断问题是否必须推理。current 必须"
        "始终是事实锚点；evidence 可以提供完成同一目标所需的公式、条件、机制或结果，但不能用"
        "多个独立事实强行改变判断。"
        "requires_reasoning=false 表示答案可由明确事实直接提取、归纳或解释；"
        "requires_reasoning=true 只允许材料足以支持计算、诊断、约束传播、因果推导或具有真实依赖"
        "的多步骤分析时使用。编码任务也按是否需要上述推理判断，不再单独分类。"
        "不要为了任何比例、配额或表面复杂度把直接问答标成需要推理。\n"
        "输出严格 JSON：decision 为 generate 或 skip；current_leaf_match 为布尔值；"
        "skip_reason 只能是 null、current_leaf_mismatch、insufficient_self_contained_content 或"
        " source_bound_content；"
        "detail 为简短理由；requires_reasoning 必须为布尔值；reasoning_requirement_reason"
        "说明为什么实际作答需要或不需要推理；usable_evidence 为数组。"
        "每项必须包含 chunk_id、shared_subject、relation_type、relation、comparison_basis、"
        "current_quote、evidence_quote。非比较关系的 comparison_basis 填 null。\n\n"
        "叶子知识点：\n"
        + json.dumps(leaf, ensure_ascii=False)
        + "\n\ncurrent chunk：\n"
        + json.dumps(
            {"chunk_id": current["chunk_id"], "content": current["content"]},
            ensure_ascii=False,
        )
        + "\n\nevidence candidates：\n"
        + json.dumps(candidates, ensure_ascii=False)
    )


def validate_generation_relevance_gate(
    response: dict[str, Any],
    *,
    current: dict[str, Any],
    evidence: list[dict[str, Any]],
) -> dict[str, Any]:
    decision = str(response.get("decision") or "").strip()
    if decision not in {"generate", "skip"}:
        raise ValueError("decision must be generate or skip")
    current_leaf_match = response.get("current_leaf_match")
    if not isinstance(current_leaf_match, bool):
        raise ValueError("current_leaf_match must be a boolean")
    detail = str(response.get("detail") or "").strip()
    if not detail:
        raise ValueError("detail must be a non-empty string")
    skip_reason_value = response.get("skip_reason")
    skip_reason = None if skip_reason_value is None else str(skip_reason_value).strip()
    if decision == "skip" and skip_reason not in SKIP_REASONS:
        raise ValueError("skip decision requires a supported skip_reason")
    if decision == "generate" and skip_reason not in {None, "", "null"}:
        raise ValueError("generate decision must not include skip_reason")
    if not current_leaf_match and (
        decision != "skip" or skip_reason != "current_leaf_mismatch"
    ):
        raise ValueError("current/leaf mismatch must be skipped")

    requires_reasoning = response.get("requires_reasoning")
    if decision == "generate" and not isinstance(requires_reasoning, bool):
        raise ValueError("requires_reasoning must be a boolean")
    reasoning_requirement_reason = str(
        response.get("reasoning_requirement_reason") or ""
    ).strip()
    if decision == "generate" and not reasoning_requirement_reason:
        raise ValueError("reasoning_requirement_reason must be a non-empty string")

    usable = response.get("usable_evidence")
    if not isinstance(usable, list):
        raise ValueError("usable_evidence must be a list")
    evidence_by_id = {item["chunk_id"]: item for item in evidence}
    normalized_current = normalize_evidence_text(str(current.get("content") or ""))
    normalized_usable = []
    seen_ids: set[str] = set()
    for index, item in enumerate(usable, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"usable_evidence[{index}] must be an object")
        chunk_id = str(item.get("chunk_id") or "")
        if chunk_id not in evidence_by_id:
            raise ValueError(f"usable_evidence[{index}] references unknown chunk_id")
        if chunk_id in seen_ids:
            continue
        seen_ids.add(chunk_id)
        shared_subject = str(item.get("shared_subject") or "").strip()
        relation_type = str(item.get("relation_type") or "").strip()
        relation = str(item.get("relation") or "").strip()
        comparison_basis_value = item.get("comparison_basis")
        comparison_basis = (
            None
            if comparison_basis_value is None
            else str(comparison_basis_value).strip() or None
        )
        current_quote = str(item.get("current_quote") or "").strip()
        evidence_quote = str(item.get("evidence_quote") or "").strip()
        if not shared_subject or not relation:
            continue
        if relation_type not in RELATION_TYPES:
            continue
        if relation_type == "valid_comparison" and not comparison_basis:
            continue
        if relation_type != "valid_comparison" and comparison_basis:
            continue
        normalized_current_quote = normalize_evidence_text(current_quote)
        normalized_evidence_quote = normalize_evidence_text(evidence_quote)
        if len(normalized_current_quote) < 8 or len(normalized_evidence_quote) < 8:
            continue
        if normalized_current_quote not in normalized_current:
            continue
        normalized_evidence_content = normalize_evidence_text(
            str(evidence_by_id[chunk_id].get("content") or "")
        )
        if normalized_evidence_quote not in normalized_evidence_content:
            continue
        normalized_usable.append(
            {
                "chunk_id": chunk_id,
                "shared_subject": shared_subject,
                "relation_type": relation_type,
                "relation": relation,
                "comparison_basis": comparison_basis,
                "current_quote": current_quote,
                "evidence_quote": evidence_quote,
            }
        )
    if decision == "skip":
        normalized_usable = []
    return {
        "decision": decision,
        "current_leaf_match": current_leaf_match,
        "skip_reason": None if decision == "generate" else skip_reason,
        "detail": detail,
        "requires_reasoning": requires_reasoning if decision == "generate" else None,
        "reasoning_requirement_reason": reasoning_requirement_reason,
        "usable_evidence_chunk_ids": [item["chunk_id"] for item in normalized_usable],
        "usable_evidence": normalized_usable,
    }


def build_qa_prompt(
    *,
    leaf: dict[str, Any],
    current: dict[str, Any],
    evidence: list[dict[str, Any]],
    qa_plan: dict[str, Any] | None = None,
    relevance_gate: dict[str, Any] | None = None,
) -> str:
    plan = qa_plan or {}
    language = plan.get("language") or "source"
    language_instruction = {
        "zh": "问题和答案使用中文；英文缩写、公式和专有名词可保留原文。",
        "en": "Write the question and answer in English; preserve source symbols and formulas.",
    }.get(language, "Use the main language of the current chunk consistently.")
    answer_length = list(plan.get("answer_length_chars") or [80, 800])
    requires_reasoning = bool(
        relevance_gate.get("requires_reasoning") if relevance_gate else False
    )
    allowed_ids = list(
        (relevance_gate or {}).get("usable_evidence_chunk_ids") or []
    )
    composition_plan = (relevance_gate or {}).get("composition_plan")
    composition_mode = (
        composition_plan.get("mode")
        if isinstance(composition_plan, dict)
        else "current_only"
    )
    evidence_usage_policy = (
        composition_plan.get("evidence_usage_policy")
        if isinstance(composition_plan, dict)
        else "current_only"
    )
    if isinstance(composition_plan, dict):
        if evidence_usage_policy != "prefer_multiple_allow_subset":
            raise ValueError("unsupported V13 evidence usage policy")
        composition_intro = (
            "前置门控给出的是候选证据池，不是必用清单。应优先尝试自然使用多个 chunk，"
            "但可以删除任意冗余、泄露答案或不能服务同一目标的候选。\n"
        )
        composition_target_rule = (
            "自行从候选池设计一个不泄露答案的清晰技术目标。current 必须使用；其他 chunk 只有在"
            "为答案增加题干未给出的必要条件、公式、机制、诊断线索或约束时才使用。若多个候选都"
            "满足该条件，应尽量使用多个；否则退回较小子集或 current-only。\n"
        )
        composition_evidence_rule = (
            "只能使用候选池中的 evidence，计划外材料必须完全忽略。usable_evidence_chunk_ids 只列"
            "最终实际用于 answer_claims 的 evidence，可为候选池的任意子集，也可为空。不得为满足"
            "多 chunk 形式而引用没有改变答案的材料。\n"
        )
    else:
        composition_intro = (
            "前置门控给出的 usable_evidence_chunk_ids 是允许使用的白名单，不是必用清单。"
            "可以只用 current；只有当白名单证据为同一个技术目标提供实质性新事实时才使用。\n"
        )
        composition_target_rule = "问题只能围绕一个清晰的技术目标。\n"
        composition_evidence_rule = (
            "只能使用白名单中的 evidence；白名单外材料必须完全忽略。"
            "usable_evidence_chunk_ids 只列出最终实际引用的 evidence，可为空数组。\n"
        )
    chunks = [
        {
            "role": "current",
            "chunk_id": current["chunk_id"],
            "content": current["content"],
        }
    ]
    chunks.extend(
        {
            "role": "evidence_candidate",
            "rank": index,
            "chunk_id": item["chunk_id"],
            "content": item["content"],
        }
        for index, item in enumerate(evidence, start=1)
    )
    if isinstance(composition_plan, dict):
        safe_contributions = [
            {
                "chunk_id": item.get("chunk_id"),
                "role": item.get("role"),
            }
            for item in composition_plan.get("contributions") or []
            if isinstance(item, dict)
        ]
        generation_plan = {
            "mode": composition_mode,
            "evidence_usage_policy": evidence_usage_policy,
            "candidate_pool_chunk_ids": composition_plan.get(
                "candidate_pool_chunk_ids"
            )
            or [current["chunk_id"], *allowed_ids],
            "candidate_roles": safe_contributions,
        }
        generation_gate_view = {
            "decision": (relevance_gate or {}).get("decision"),
            "requires_reasoning": requires_reasoning,
            "usable_evidence_chunk_ids": allowed_ids,
            "composition_plan": generation_plan,
        }
    else:
        generation_plan = composition_plan
        generation_gate_view = relevance_gate or {}
    return (
        f"请基于 1 个 current chunk 和 {len(evidence)} 个候选 evidence chunks 生成 1 条高质量技术 QA。\n"
        + composition_intro
        + "生成约束：\n"
        + json.dumps(
            {
                "requires_reasoning": requires_reasoning,
                "language": language,
                "answer_length_chars": answer_length,
                "composition_mode": composition_mode,
                "candidate_evidence_chunk_ids": allowed_ids,
                "composition_plan": generation_plan,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n要求：\n"
        "1. current chunk 是事实锚点；叶子路径只用于理解归属，不能作为事实来源。"
        + composition_target_rule
        + "写答案前必须做原子目标自检：question 只能有一个可判定的最终答案槽，例如计算一个量、诊断"
        "一个原因、预测一个结果、选择一个方案或解释一个机制。不得写成‘说明 A，并解释 B’、‘列出"
        "A、B、C’、‘比较 A，同时讨论 B’。必要步骤可以只在解题过程中使用，不能显式变成并列子问。"
        "使用反事实删除测试：删除某一步或某个证据后，如果最终答案槽仍能填入同一个结论，只是少了"
        "背景、例子、属性、优缺点或适用边界，该部分必须移除；只有删除会让最终答案改变、无法计算、"
        "无法诊断或无法作出题目要求的唯一工程选择时才允许保留。不能用‘让答案更完整’作为组合多个"
        "事实的理由。多个互不依赖的对象、指标或案例仍然禁止拼接。"
        "requires_reasoning=false 时也可以整合少量互补事实，但不能用多个直接摘录项制造表面复杂度；"
        "requires_reasoning=true 时，答案必须通过计算、诊断、因果链、约束传播或证据间真实综合才能"
        "得到同一个最终结论。\n"
        + "2. 题目和答案必须严格自包含。这里的自包含只表示：读者只看 QA 就能识别技术对象、任务、"
        "必要边界条件，以及所有非通用符号和单位；自包含绝不表示题干应当包含或暗示答案。"
        "question 不得写出最终数值、目标选项、待解释机制、决定性因果关系或它们的近义改写；不得把"
        "answer 中最关键的技术命题先放进题干，再要求换一种说法。对于选型题，题干可以给工程目标和"
        "真实约束，但不能直接给出只会指向唯一选项的结论性判据；对于机制题，题干可以描述现象，不能"
        "同时陈述造成该现象的机制；对于公式题，如果所求本身是公式或关系，题干不得提前给出该公式。"
        "只有当目标明确是应用已给公式完成计算时，才可以在题干提供公式和输入值。答案必须至少增加"
        "一个题干中没有出现、且由 source chunk 支持的关键技术命题；若只需复制、同义改写或把题干"
        "中的结论换序即可作答，必须重新设计问题或 skip。禁止出现 Chapter 7、"
        "Section 2.1、Fig. 3、Table 4、Eq. (5)、第7章、图3、表4、公式(5) 等教材坐标；"
        "禁止问‘某章涵盖哪些主题’，也禁止写‘根据本章/上述材料/原文/如下图表’。"
        "如果来源通过图表表达了一个完整事实，应直接陈述该事实，不得保留图表编号。\n"
        "3. QA 还必须具有来源独立性和知识可迁移性。执行来源遮蔽测试：删除作者、论文/报告身份和"
        "引用坐标、"
        "标准号与字段/字节位置、软件/版本/命令/文件名、产品型号、实验样品和演示系统身份后，"
        "问题仍应成立，答案仍应是通用机制、公式、方法、设计原则或工程决策。禁止询问某论文报告"
        "或某实验观察了什么、某演示器提高多少、某标准字段是什么、某软件命令怎样写、某专有实现"
        "有什么结果或限制。经典方法、算法、模型、测试法、工艺法或分析框架的规范名称本身是可保留"
        "的技术概念；若它具有可独立复述的步骤、机制或适用条件，且能脱离作者、首篇论文、样品和专有"
        "实现迁移使用，可以直接围绕该方法生成，不得因为名称源自论文或冠有人名就拒绝。方法名不能"
        "成为伪装：论文独有模块组合、一次 ablation/benchmark、报告提升值、单样品结果和专有实现"
        "局限仍必须拒绝。材料中的实验可用于抽取一般机制；具体数值只能作为题内已给出的计算条件，"
        "不能作为需要记忆的报告结果。无法抽象时输出 skip_reason=source_bound_content。\n"
        "4. 不得设计必须查看未提供图片、表格、上下文段落或某本教材目录才能回答的问题。"
        "若 current 无法改写为独立问题，输出 skip_reason=insufficient_self_contained_content。\n"
        "5. 如果问题或答案使用公式，必须在 QA 中写出完整公式并定义每个非通用符号、输入条件和单位；"
        "不能只引用公式编号。\n"
        "6. evidence 完全可选。不要因为检索到了证据、希望增加难度或希望跨来源，就制造比较、因果或系统联系。"
        "光学聚焦效率与逆变器电能转换效率、传感器输入分辨率与图像像素分辨率都不是有效比较。"
        "比较只有在物理量定义、单位/归一化方式、系统边界一致，或来源明确建立比较时才允许。\n"
        "7. "
        + composition_evidence_rule
        + f"8. {language_instruction} requires_reasoning 固定为 "
        + str(requires_reasoning).lower()
        + "。"
        + REASONING_REQUIRED_INSTRUCTIONS[requires_reasoning]
        + "\n9. 答案中的事实必须由提供的 chunk 明确支持。答案正文必须直接陈述技术结论，禁止写"
        "‘材料指出、原文说明、文中给出、根据资料、the source states、according to the provided text’"
        "等来源叙事。证据未定义的因果、结构、边界条件或时效性不得自行补全。"
        "优先准确和自然，不追求预设难度、claim 数量或多 chunk 数量。\n"
        "10. 将答案拆成 1 至 8 个必要的原子结论 answer_claims。第一条及至少一条 claim 必须引用 current。"
        "每个 evidence.quote 必须从对应 content 连续原样复制，禁止翻译、改写或拼接。答案中的每个事实"
        "都必须被 claims 覆盖。\n"
        "11. 输出严格 JSON。成功时字段为 generation_status（固定 generated）、"
        "usable_evidence_chunk_ids、question、answer、generation_rationale、requires_reasoning、language、"
        "knowledge_points、answer_claims。不要输出 difficulty 或 used_chunk_ids。\n"
        "跳过时只输出 {\"generation_status\":\"skip\",\"skip_reason\":"
        "\"current_leaf_mismatch、insufficient_self_contained_content 或 source_bound_content\","
        "\"skip_detail\":\"简短说明\",\"usable_evidence_chunk_ids\":[]}。\n"
        "输出前先执行答案泄漏测试：遮住 answer 和 source chunks，只看 question；如果可以直接复制、"
        "同义改写或根据题干中的结论性判据立即写出答案，必须重写 question。随后对最终实际使用的"
        "evidence 执行删除测试，并在 generation_rationale 中说明唯一 final_answer_slot，以及删除每个"
        "实际保留 evidence 后答案会发生的具体变化。没有实际使用的候选不需要解释。‘答案会不完整、"
        "背景会减少、边界会缺失’都不是保留 evidence 的合格理由。\n"
        "answer_claims 格式：[{\"claim\":\"原子结论\",\"evidence\":[{\"chunk_id\":\"...\","
        "\"quote\":\"对应 content 中的连续原文\"}]}]。\n\n"
        "前置门控结果：\n"
        + json.dumps(generation_gate_view, ensure_ascii=False, indent=2)
        + "\n\n叶子知识点：\n"
        + json.dumps(leaf, ensure_ascii=False)
        + "\n\n材料：\n"
        + json.dumps(chunks, ensure_ascii=False)
    )


def validate_qa_response(
    response: dict[str, Any],
    *,
    current: dict[str, Any],
    evidence: list[dict[str, Any]],
    qa_plan: dict[str, Any] | None = None,
    relevance_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    generation_status = str(response.get("generation_status") or "generated").strip()
    if generation_status == "skip":
        skip_reason = str(response.get("skip_reason") or "").strip()
        if skip_reason not in SKIP_REASONS:
            raise ValueError(
                "skip_reason must be current_leaf_mismatch, "
                "insufficient_self_contained_content, or source_bound_content"
            )
        skip_detail = str(response.get("skip_detail") or "").strip()
        if not skip_detail:
            raise ValueError("skip_detail must be a non-empty string")
        usable_ids = response.get("usable_evidence_chunk_ids")
        if usable_ids != []:
            raise ValueError("skipped output must have an empty usable_evidence_chunk_ids")
        return {
            "generation_status": "skip",
            "skip_reason": skip_reason,
            "skip_detail": skip_detail,
            "usable_evidence_chunk_ids": [],
        }
    if generation_status != "generated":
        raise ValueError("generation_status must be generated or skip")

    plan = qa_plan or {}
    errors: list[str] = []
    warnings: list[str] = []
    for field in ("question", "answer"):
        value = response.get(field)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{field} must be a non-empty string")
        else:
            errors.extend(
                format_self_containment_issues(
                    field, find_self_containment_issues(value)
                )
            )
            errors.extend(
                format_source_binding_issues(
                    field, find_source_binding_issues(value)
                )
            )
    if not isinstance(response.get("generation_rationale"), str):
        warnings.append("generation_rationale is missing or not a string")

    language = plan.get("language")
    if language:
        if response.get("language") != language:
            errors.append(f"language must equal planned value {language!r}")
        combined_text = f"{response.get('question') or ''} {response.get('answer') or ''}"
        has_chinese = bool(re.search(r"[\u4e00-\u9fff]", combined_text))
        if language == "zh" and not has_chinese:
            errors.append("planned Chinese QA contains no Chinese text")
        if language == "en" and has_chinese:
            errors.append("planned English QA contains Chinese text")
    if relevance_gate is not None:
        expected_requires_reasoning = relevance_gate.get("requires_reasoning")
        if response.get("requires_reasoning") is not expected_requires_reasoning:
            errors.append(
                "requires_reasoning must equal relevance-gate value "
                f"{expected_requires_reasoning!r}"
            )
    if plan.get("answer_length_chars"):
        minimum_length, maximum_length = plan["answer_length_chars"]
        answer_length = len(str(response.get("answer") or ""))
        if not minimum_length <= answer_length <= maximum_length:
            warnings.append(
                f"answer length {answer_length} is outside planned range "
                f"{minimum_length} to {maximum_length}"
            )

    knowledge_points = response.get("knowledge_points")
    if not isinstance(knowledge_points, list) or not knowledge_points:
        warnings.append("knowledge_points is missing or empty")

    ordered_materials = [current, *evidence]
    material_by_id = {item["chunk_id"]: item for item in ordered_materials}
    selected_value = response.get("usable_evidence_chunk_ids")
    if not isinstance(selected_value, list):
        errors.append("usable_evidence_chunk_ids must be a list")

    claims = response.get("answer_claims")
    used_ids: set[str] = set()
    if not isinstance(claims, list) or not claims:
        errors.append("answer_claims must be a non-empty list")
    else:
        if not 1 <= len(claims) <= 8:
            warnings.append("answer_claims is outside the preferred 1 to 8 range")
        for claim_index, claim in enumerate(claims, start=1):
            if not isinstance(claim, dict):
                errors.append(f"answer_claims[{claim_index}] must be an object")
                continue
            claim_text = claim.get("claim")
            if not isinstance(claim_text, str) or not claim_text.strip():
                errors.append(f"answer_claims[{claim_index}].claim is empty")
            else:
                errors.extend(
                    format_self_containment_issues(
                        f"answer_claims[{claim_index}].claim",
                        find_self_containment_issues(claim_text),
                    )
                )
                errors.extend(
                    format_source_binding_issues(
                        f"answer_claims[{claim_index}].claim",
                        find_source_binding_issues(claim_text),
                    )
                )
            support = claim.get("evidence")
            if not isinstance(support, list) or not support:
                errors.append(f"answer_claims[{claim_index}].evidence is empty")
                continue
            for evidence_index, item in enumerate(support, start=1):
                if not isinstance(item, dict):
                    errors.append(
                        f"answer_claims[{claim_index}].evidence[{evidence_index}] "
                        "must be an object"
                    )
                    continue
                chunk_id = str(item.get("chunk_id") or "")
                quote = str(item.get("quote") or "").strip()
                material = material_by_id.get(chunk_id)
                if material is None:
                    errors.append(
                        f"answer_claims[{claim_index}] references unknown chunk_id"
                    )
                    continue
                used_ids.add(chunk_id)
                normalized_quote = normalize_evidence_text(quote)
                normalized_content = normalize_evidence_text(
                    str(material.get("content") or "")
                )
                if len(normalized_quote) < 8:
                    errors.append(
                        f"answer_claims[{claim_index}].evidence[{evidence_index}] "
                        "quote is too short"
                    )
                elif normalized_quote not in normalized_content:
                    errors.append(
                        f"answer_claims[{claim_index}].evidence[{evidence_index}] "
                        "quote is not an exact source substring"
                    )

    if current["chunk_id"] not in used_ids:
        errors.append("answer_claims must use the current chunk")
    used_evidence_ids = used_ids - {current["chunk_id"]}
    if relevance_gate is not None:
        allowed_ids = set(relevance_gate.get("usable_evidence_chunk_ids") or [])
        if not used_evidence_ids <= allowed_ids:
            errors.append("answer_claims uses evidence outside the relevance-gate whitelist")
        composition_plan = relevance_gate.get("composition_plan")
        if isinstance(composition_plan, dict):
            composition_mode = composition_plan.get("mode")
            evidence_usage_policy = composition_plan.get("evidence_usage_policy")
            if evidence_usage_policy != "prefer_multiple_allow_subset":
                errors.append("unsupported V13 evidence usage policy")
            if composition_mode == "current_only" and used_evidence_ids:
                errors.append("current_only QA must not use evidence chunks")
    if len(used_ids) > 5:
        warnings.append("answer_claims uses more than 5 total chunks")
    if errors:
        raise ValueError("; ".join(errors))

    validated = dict(response)
    validated["generation_status"] = "generated"
    validated.pop("difficulty", None)
    validated.pop("question_category", None)
    validated.pop("question_category_reason", None)
    validated.pop("used_chunk_ids", None)
    if not isinstance(validated.get("generation_rationale"), str):
        validated["generation_rationale"] = ""
    if not isinstance(validated.get("knowledge_points"), list):
        validated["knowledge_points"] = []
    if language:
        validated["language"] = language
    if relevance_gate is not None:
        validated["requires_reasoning"] = relevance_gate["requires_reasoning"]
    validated["usable_evidence_chunk_ids"] = [
        item["chunk_id"]
        for item in evidence
        if item["chunk_id"] in used_evidence_ids
    ]
    validated["used_chunk_ids"] = [
        item["chunk_id"] for item in ordered_materials if item["chunk_id"] in used_ids
    ]
    validated["validation_status"] = "warning" if warnings else "pass"
    validated["validation_warnings"] = warnings
    return validated
