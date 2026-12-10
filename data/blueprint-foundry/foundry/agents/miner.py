"""L0 Evidence Miner.

One agent per chunk. It decomposes a User Guide chunk into evidence atoms and
does nothing else: no task design, no difficulty, no question text.

The grounding check is deterministic rather than delegated to a critic. Every
atom must carry a verbatim quote from its chunk, and the output validator
verifies that the quote actually occurs in the chunk before the result is
accepted, making the model retry when it does not. Fabricated options and
invented API names are cheapest to stop here, before they can be laundered
through three more stages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pydantic_ai import Agent, ModelRetry, RunContext

from foundry.contracts.atoms import Chunk, EvidenceAtom, MinerOutput, bind_atoms
from foundry.runtime.llm import build_model, build_model_settings
from foundry.settings import FoundrySettings
from foundry.telemetry import (
    ATTR_ATOM_COUNT,
    ATTR_CHUNK_ID,
    ATTR_SKIP_REASON,
    ATTR_SOFTWARE,
    agent_span,
    record_outcome,
)

ROLE = "miner"
PROMPT_KEY = "miner_instructions"

# Fallback only. The editable copy is configs/prompts.json (key
# ``miner_instructions``); whatever text actually wins is hashed into the run
# summary and snapshotted into the run directory.
INSTRUCTIONS = """你是半导体 EDA 工具 User Guide 的证据抽取器。你把一个 chunk 拆成最小的"可出题原子"，
不设计任务、不写题目、不判难度。

每个 atom 必须是**一个**独立事实。一个 chunk 讲了五个选项就出五个 atom，不要合并成一条
"若干选项"。

字段规则：

kind 选一个：
- option：命令行选项、开关、配置键及其取值语义
- api：函数、实体、接口、pass、属性名及其调用形态
- semantic_rule：工具或语言的行为规则、求值顺序、默认值、版本差异
- failure_mode：报错、非法用法、不支持的组合、告警条件
- artifact：产物文件、报告、波形、网表、日志及其形态
- workflow_step：多阶段流程中的一步及其前后依赖
- boundary：取值范围、边界条件、限制、容量约束

text 用**英文**书写，与 guide 原文同语言。理由：evidence_quote 是英文原文，text 换语言就多一次
翻译，翻译会和引文漂移；而且 atom 是内部记账与组合单元，不是学生看的题面——题面语言由后续
层决定，不在这里定。

evidence_quote 必须是**从 chunk 正文逐字复制**的片段，能直接支撑该 atom。禁止改写、拼接、
翻译或补全。找不到能逐字支撑的片段，就不要产出这个 atom。

verifiability 判断"基于这个 atom 出的题，validator 能不能判"：
- compile_judgable：能靠编译/综合/分析通过与否判定
- run_judgable：需要实际运行并观察输出、断言或退出码
- static_judgable：能靠静态解析产物或文本结构判定
- unjudgable：安装、构建 GHDL 自身、GUI/查看器、纯概念讲解、第三方绑定、无法确定性判定的内容

route_affinity 选一个已有验证路线（yosys / yosys-script / verilator / ghdl-vunit /
klayout-runset），仅当该 atom 明确属于某条路线时才填；否则填 none。不要为了填满而猜。

pitfall=true 用于报错、约束违反、易漏要求这类"踩坑点"。

**空结果是合法答案。** release notes、安装说明、开发者内部文档、纯叙述页面本来就不含可出题
证据。这时返回 atoms=[] 并在 skip_reason 里写明原因。禁止为了凑数把叙述句包装成 atom。
"""

_WHITESPACE = re.compile(r"\s+")


@dataclass
class MinerDeps:
    chunk: Chunk


def _normalize(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip().casefold()


def build_miner_agent(settings: FoundrySettings) -> Agent[MinerDeps, MinerOutput]:
    profile = settings.profile(ROLE)
    agent = Agent(
        build_model(settings, profile),
        deps_type=MinerDeps,
        output_type=MinerOutput,
        instructions=settings.instructions(PROMPT_KEY, INSTRUCTIONS),
        model_settings=build_model_settings(profile),
        retries=profile.attempts,
    )

    @agent.output_validator
    def check_grounding(ctx: RunContext[MinerDeps], output: MinerOutput) -> MinerOutput:
        haystack = _normalize(ctx.deps.chunk.content)
        ungrounded = [
            atom.evidence_quote
            for atom in output.atoms
            if not atom.evidence_quote.strip()
            or _normalize(atom.evidence_quote) not in haystack
        ]
        if ungrounded:
            raise ModelRetry(
                "以下 evidence_quote 不是 chunk 正文的逐字片段，无法作为证据："
                + "; ".join(repr(quote[:120]) for quote in ungrounded[:5])
                + "。请改为逐字复制，或删除无法逐字支撑的 atom。"
            )
        if not output.atoms and not output.skip_reason.strip():
            raise ModelRetry("atoms 为空时必须给出 skip_reason。")
        return output

    return agent


async def mine_chunk(
    agent: Agent[MinerDeps, MinerOutput], chunk: Chunk
) -> tuple[list[EvidenceAtom], MinerOutput]:
    """Mine one chunk. Raises on transport/validation failure after retries."""
    with agent_span(
        ROLE,
        **{ATTR_CHUNK_ID: chunk.chunk_id, ATTR_SOFTWARE: chunk.software},
    ) as span:
        try:
            result = await agent.run(_prompt(chunk), deps=MinerDeps(chunk=chunk))
        except Exception as exc:
            record_outcome(span, "error", error=exc)
            raise
        atoms = bind_atoms(chunk, result.output)
        span.set_attribute(ATTR_ATOM_COUNT, len(atoms))
        if not atoms:
            span.set_attribute(ATTR_SKIP_REASON, result.output.skip_reason[:200])
        record_outcome(span, "ok" if atoms else "skip")
        return atoms, result.output


def _prompt(chunk: Chunk) -> str:
    section = " > ".join(chunk.section_path) if chunk.section_path else "(no section path)"
    return (
        f"software: {chunk.software}\n"
        f"page: {chunk.page}\n"
        f"section_path: {section}\n\n"
        "chunk 正文：\n<chunk>\n"
        f"{chunk.content}\n"
        "</chunk>"
    )
