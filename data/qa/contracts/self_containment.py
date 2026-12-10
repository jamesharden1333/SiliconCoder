"""Deterministic checks for textbook-bound and source-bound QA wording.

The source chunks may legitimately contain chapter, figure, table, or equation
references. Training questions and answers must not depend on those external
coordinates because the learner will not receive the original book.
"""

from __future__ import annotations

import re


_BOUND_REFERENCE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "numbered_source_reference",
        re.compile(
            r"\b(?:chapter|section|figure|fig\.?|table|equation|eq\.?)\s*"
            r"(?:no\.?\s*)?[A-Z]?[（(]?[0-9]+[A-Z0-9_.\-–—]*[）)]?",
            re.IGNORECASE,
        ),
    ),
    (
        "numbered_source_reference",
        re.compile(
            r"(?:第\s*[一二三四五六七八九十百千万零〇两0-9]+\s*[章节篇部]|"
            r"(?:图|表|公式|方程|式)\s*[（(]?[A-Za-z]?[0-9]+[A-Za-z0-9_.\-–—]*[）)]?)"
        ),
    ),
    (
        "deictic_figure_or_table_reference",
        re.compile(
            r"\b(?:as\s+)?(?:shown|listed|given|illustrated|depicted)\s+in\s+"
            r"(?:the\s+)?(?:above|below|following|preceding)?\s*"
            r"(?:figure|fig\.?|table|equation|eq\.?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "deictic_figure_or_table_reference",
        re.compile(r"(?:如|见)(?:上|下|前|后)?(?:图|表|式|公式|方程)(?:所示|所列|中)?"),
    ),
    (
        "source_navigation_reference",
        re.compile(
            r"\b(?:this|the|above|following|preceding)\s+"
            r"(?:chapter|section|book|textbook|passage|excerpt)\b|"
            r"\b(?:provided|given|above|following)\s+"
            r"(?:material|text|passage|excerpt)\b|\bthe\s+source\s+text\b",
            re.IGNORECASE,
        ),
    ),
    (
        "source_navigation_reference",
        re.compile(r"(?:本书|本教材|本章|本节|本文|上述材料|给定材料|所给材料|原文中)"),
    ),
    (
        "source_narration_reference",
        re.compile(
            r"(?:(?:根据|依照|按照)\s*)?(?:所给|给定|上述)?"
            r"(?:材料|原文|文中|资料)(?:中)?(?:并未|未)?(?:明确|清楚)?"
            r"(?:指出|说明|表明|给出|显示|可知)"
        ),
    ),
    (
        "source_narration_reference",
        re.compile(
            r"\b(?:according\s+to|as\s+(?:stated|described)\s+in)\s+"
            r"(?:the\s+)?(?:provided\s+|given\s+)?"
            r"(?:material|source|text|passage)\b|"
            r"\b(?:the\s+)?(?:provided\s+|given\s+)?"
            r"(?:material|source(?:\s+text)?|text|passage)\s+"
            r"(?:states|indicates|shows|specifies|reports)\b",
            re.IGNORECASE,
        ),
    ),
)


_SOURCE_BINDING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "named_standard_identifier",
        re.compile(
            r"\b(?:JESD[A-Z0-9_.-]*|JEDEC|IEC\s*\d{3,}[A-Z0-9_.-]*|"
            r"IPC[-\s]\d+[A-Z0-9_.-]*|SEMI\s+[A-Z]\d+[A-Z0-9_.-]*|"
            r"MO-\d+[A-Z0-9_.-]*|GB/T\s*\d+[A-Z0-9_.-]*)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "named_software_or_artifact",
        re.compile(
            r"\b(?:Silvaco|ATHENA|ATLAS|Deckbuild|VictoryCell|TonyPlot)\b|"
            r"\b[A-Za-z0-9_-]+\.(?:str|lay)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "source_report_framing",
        re.compile(
            r"\b(?:this|the)\s+(?:paper|study|research|report|experiment|"
            r"demonstrator|prototype)\b|\bcurrent\s+implementation\b|"
            r"\b(?:reported|demonstrated)\s+(?:that|to|a|an|\d)",
            re.IGNORECASE,
        ),
    ),
    (
        "source_report_framing",
        re.compile(
            r"(?:本|该)(?:论文|研究|报告|实验|实现)|"
            r"(?:论文|研究|实验)(?:报告|表明|发现)|(?:演示器|原型机)(?:达到|实现|显示)"
        ),
    ),
)


def find_self_containment_issues(text: str) -> list[dict[str, str]]:
    """Return unique textbook-bound references found in generated QA text."""

    issues: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for issue_type, pattern in _BOUND_REFERENCE_PATTERNS:
        for match in pattern.finditer(str(text or "")):
            excerpt = match.group(0).strip()
            key = (issue_type, excerpt.casefold())
            if key in seen:
                continue
            seen.add(key)
            issues.append({"type": issue_type, "excerpt": excerpt})
    return issues


def format_self_containment_issues(
    field: str, issues: list[dict[str, str]]
) -> list[str]:
    return [
        f"{field} is not self-contained ({item['type']}): {item['excerpt']!r}"
        for item in issues
    ]


def find_source_binding_issues(text: str) -> list[dict[str, str]]:
    """Return obvious standard, software, or report-specific dependencies."""

    issues: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for issue_type, pattern in _SOURCE_BINDING_PATTERNS:
        for match in pattern.finditer(str(text or "")):
            excerpt = match.group(0).strip()
            key = (issue_type, excerpt.casefold())
            if key in seen:
                continue
            seen.add(key)
            issues.append({"type": issue_type, "excerpt": excerpt})
    return issues


def format_source_binding_issues(
    field: str, issues: list[dict[str, str]]
) -> list[str]:
    return [
        f"{field} is source-bound ({item['type']}): {item['excerpt']!r}"
        for item in issues
    ]
