"""Deterministic blocking checks for Blueprint project contracts."""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTRACT_CATALOG = json.loads(
    (PROJECT_ROOT / "configs" / "blueprint_project_contracts.json").read_text(
        encoding="utf-8"
    )
)
ROUTE_RULES = dict(CONTRACT_CATALOG.get("routes") or {})
MANAGED_SOFTWARE = {"ghdl", "verilator", "yosys", "klayout"}
FILE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\."
    r"(?:v|sv|vh|vhd|vhdl|ys|drc|lvs|rb|py|lym|lyt|lyp|oas|gds|cdl|json|xml|log|txt|"
    r"fst|vcd|cpp|cc|cxx|h|hpp|sh|vlt|mk|cfg|ini|lib|dat|psl|tcl|lef|def))\b",
    re.IGNORECASE,
)
BARE_FILE_RE = re.compile(r"\b(?:Makefile|CMakeLists\.txt|commands\.txt)\b", re.IGNORECASE)
HARNESS_PROMISE_RE = re.compile(
    r"provided by the harness"
    r"|harness-side"
    r"|harness will (?:provide|inject|supply)"
    r"|c(?:\+\+)?(?:\s+implementation|\s+source)[^\n]{0,80}provided"
    r"|dpi(?:-c)? source",
    re.IGNORECASE,
)
HIDDEN_IMPL_RE = re.compile(
    r"\b(?:dpi(?:-c)?|sc_main|sim_main|tb\.cpp|wrapper)[^\n]{0,40}"
    r"(?:provided|injected|supplied|harness)",
    re.IGNORECASE,
)
VIRTUAL_CONTEXT_PATTERNS = {
    "verilator": (
        r"hidden\s+(?:c\+\+\s+)?(?:wrapper|testbench)",
        r"harness\s+(?:c\+\+\s+)?(?:wrapper|testbench)",
        r"provided\s+(?:c\+\+\s+)?(?:wrapper|testbench)",
        r"隐藏[^\n]{0,24}(?:wrapper|testbench|测试平台|包装器)",
        r"harness[^\n]{0,24}(?:提供|注入)[^\n]{0,24}(?:wrapper|testbench|测试平台|包装器)",
        # 纯 Verilog 路线：禁止 C++ harness/DPI  flavor 的任务设定。
        # 用户明确要求 Verilator 题只用 SV 设计 + SV testbench（tb_*/ *_tb），
        # 指南里讲 C++ testbench/verilated main 的 evidence 应改写成 SV 或 skip。
        r"\bc\+\+\s*(?:main|testbench|harness|wrapper|bench)",
        r"\bverilated\b",
        r"\bsc_main\b",
        r"\bsvdpi\b",
        r"\b__?dpi\.h\b",
        r"\bdpi(?:-c)?\s+import",
        r"\bverilator\s+(?:--)?(?:cc|exe|main|build)[^\n]{0,30}c\+\+",
    ),
    "ghdl-vunit": (
        r"hidden\s+(?:vunit\s+)?(?:runner|testbench|source)",
        r"harness\s+(?:vunit\s+)?(?:runner|testbench|source)",
        r"provided\s+(?:vunit\s+)?(?:runner|testbench|source)",
        r"隐藏[^\n]{0,24}(?:runner|testbench|source|测试平台|运行器|源文件)",
        r"harness[^\n]{0,24}(?:提供|注入)[^\n]{0,24}(?:runner|testbench|source|测试平台|运行器|源文件)",
    ),
}


def _spec_paths(contract: dict[str, Any], key: str) -> list[str]:
    paths = []
    for item in contract.get(key) or []:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict) and item.get("path"):
            paths.append(str(item["path"]))
    return paths


def _normalize(path: str) -> str:
    return str(PurePosixPath(path.replace("\\", "/")))


def _basename(path: str) -> str:
    return PurePosixPath(_normalize(path)).name.casefold()


def allowed_world_names(contract: dict[str, Any]) -> set[str]:
    """Student, fixture, generated, and declared output files that may appear in a question."""
    route = str(contract.get("validator_route") or "").strip()
    route_rule = ROUTE_RULES.get(route) or {}
    names = {
        _basename(path)
        for path in [
            *_spec_paths(contract, "context_files"),
            *_spec_paths(contract, "answer_files"),
            *_spec_paths(contract, "output_files"),
            *_spec_paths(contract, "output_artifacts"),
            *(str(path) for path in route_rule.get("provided_files") or []),
            *(str(path) for path in route_rule.get("generated_files") or []),
            *(str(path) for path in route_rule.get("validator_files") or []),
        ]
        if path
    }
    answer_suffixes = {
        str(value).casefold()
        for value in route_rule.get("answer_suffixes") or []
        if str(value).startswith(".")
    }
    for item in contract.get("answer_files") or []:
        if not isinstance(item, dict):
            continue
        for suffix in item.get("allowed_suffixes") or []:
            if str(suffix).startswith("."):
                answer_suffixes.add(str(suffix).casefold())
        pattern = str(item.get("path_pattern") or "")
        path = str(item.get("path") or "")
        if pattern.endswith(".*") or "<" in path or "{" in path:
            stem = pattern[:-2] if pattern.endswith(".*") else "answer"
            stem = PurePosixPath(stem.replace("\\", "/")).name or "answer"
            for suffix in answer_suffixes:
                names.add(f"{stem}{suffix}".casefold())
    names.update({"workload-result.json", "result.json", "validate.sh"})
    return names


def referenced_file_names(text: str) -> set[str]:
    names = {_basename(match.group(1)) for match in FILE_REF_RE.finditer(text or "")}
    names.update(match.group(0).casefold() for match in BARE_FILE_RE.finditer(text or ""))
    return names


def find_question_world_issues(question: str, contract: dict[str, Any]) -> list[str]:
    """Reject questions that invent files or a harness the route does not materialize."""
    issues: list[str] = []
    allowed = allowed_world_names(contract)
    extra = sorted(referenced_file_names(question) - allowed)
    if extra:
        issues.append(
            "Question names files outside the project world: "
            + ", ".join(extra)
            + "; only answer_files, fixture files, generated files, and declared outputs may appear"
        )
    harness_owned = any(
        isinstance(item, dict)
        and str(item.get("provided_by") or "").casefold() == "harness"
        for item in (contract.get("context_files") or [])
    )
    if HARNESS_PROMISE_RE.search(question or "") and not harness_owned:
        issues.append(
            "Question promises a harness-provided file or implementation, but context_files is empty"
        )
    if HIDDEN_IMPL_RE.search(question or "") and not extra:
        extra_impl = sorted(
            name
            for name in referenced_file_names(question)
            if name.endswith((".cpp", ".cc", ".cxx", ".h", ".hpp")) and name not in allowed
        )
        if extra_impl or re.search(r"dpi", question or "", re.IGNORECASE):
            if not any(name.endswith((".cpp", ".cc", ".c")) for name in allowed):
                issues.append(
                    "Question assumes a hidden DPI/C++ harness implementation that the validator does not provide"
                )
    return issues


def _suffix(path: str) -> str:
    return PurePosixPath(_normalize(path)).suffix.casefold()


def _issue(field: str, issue: str, repair_action: str) -> dict[str, str]:
    return {
        "field": field,
        "severity": "blocking",
        "issue": issue,
        "repair_action": repair_action,
    }


def _managed_route(blueprint: dict[str, Any], route: str) -> bool:
    software = str(blueprint.get("software") or "").strip().casefold()
    if software in MANAGED_SOFTWARE:
        return True
    return route in ROUTE_RULES


def find_blueprint_static_issues(blueprint: dict[str, Any]) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    contract = blueprint.get("project_contract")
    if not isinstance(contract, dict):
        return [
            _issue(
                "project_contract",
                "project_contract is missing or is not an object",
                "declare working_directory, entrypoint, context/answer/output files",
            )
        ]

    route = str(contract.get("validator_route") or "").strip()
    route_rule = ROUTE_RULES.get(route)
    if _managed_route(blueprint, route) and not route_rule:
        issues.append(
            _issue(
                "project_contract.validator_route",
                f"validator route {route!r} has no materialized contract",
                "select a supported route from configs/blueprint_project_contracts.json",
            )
        )

    working = _normalize(str(contract.get("working_directory") or ".")).rstrip("/")
    working_parts = () if working in {"", "."} else PurePosixPath(working).parts
    for key in ("context_files", "answer_files", "output_files", "output_artifacts"):
        for path in _spec_paths(contract, key):
            normalized = _normalize(path)
            path_parts = PurePosixPath(normalized).parts
            if working_parts and path_parts[: len(working_parts)] == working_parts:
                issues.append(
                    _issue(
                        f"project_contract.{key}",
                        f"path {normalized!r} repeats working_directory {working!r}; the runtime would resolve the directory twice",
                        f"make the path relative to {working!r}",
                    )
                )

    entrypoint = str(contract.get("entrypoint") or "").strip()
    if not entrypoint:
        issues.append(
            _issue(
                "project_contract.entrypoint",
                "entrypoint is empty",
                "declare the exact command executed from working_directory",
            )
        )

    answer_paths = _spec_paths(contract, "answer_files")
    context_paths = _spec_paths(contract, "context_files")
    output_paths = [
        *_spec_paths(contract, "output_files"),
        *_spec_paths(contract, "output_artifacts"),
    ]
    direct_tool = bool(
        re.match(
            r"^(?:env\s+\S+\s+)*(?:ghdl|verilator|yosys|klayout)(?:\s|$)",
            entrypoint,
        )
    )
    if answer_paths and entrypoint and direct_tool:
        command_tokens = set(re.findall(r"[A-Za-z0-9_./*<>-]+", entrypoint))
        referenced = any(
            path in entrypoint
            or PurePosixPath(path).name in command_tokens
            or "<student" in entrypoint.casefold()
            for path in answer_paths
        )
        if not referenced:
            issues.append(
                _issue(
                    "project_contract.entrypoint",
                    "entrypoint does not reference any declared answer file or student-file placeholder",
                    "invoke the declared student deliverable in the entrypoint",
                )
            )

    if route_rule:
        expected_fixture = str(route_rule.get("fixture_id") or "")
        fixture_id = str(contract.get("fixture_id") or "")
        if expected_fixture and fixture_id != expected_fixture:
            issues.append(
                _issue(
                    "project_contract.fixture_id",
                    f"route {route!r} requires fixture_id {expected_fixture!r}",
                    f"set fixture_id to {expected_fixture!r}",
                )
            )
        if not expected_fixture and fixture_id:
            issues.append(
                _issue(
                    "project_contract.fixture_id",
                    f"route {route!r} does not materialize fixture {fixture_id!r}",
                    "remove fixture_id and deliver every mutable file through answer_files",
                )
            )

        provided = {_basename(path) for path in route_rule.get("provided_files") or []}
        generated = {_basename(path) for path in route_rule.get("generated_files") or []}
        answer_names = {_normalize(path) for path in answer_paths}
        for item in contract.get("context_files") or []:
            if isinstance(item, str):
                path = item
                owner = ""
            elif isinstance(item, dict):
                path = str(item.get("path") or "")
                owner = str(item.get("provided_by") or "").strip().casefold()
            else:
                continue
            normalized = _normalize(path)
            name = _basename(path)
            if owner == "harness" and name not in provided:
                issues.append(
                    _issue(
                        "project_contract.context_files",
                        f"harness file {normalized!r} is absent from route {route!r} fixture",
                        "move the file into answer_files or create and version a real fixture route",
                    )
                )
            elif owner == "generated" and name not in generated:
                issues.append(
                    _issue(
                        "project_contract.context_files",
                        f"generated file {normalized!r} is not produced by route {route!r}",
                        "move the file into answer_files or add a deterministic materializer",
                    )
                )
            elif owner == "student" and normalized not in answer_names:
                issues.append(
                    _issue(
                        "project_contract.context_files",
                        f"student-owned context file {normalized!r} is missing from answer_files",
                        "declare the file once in answer_files",
                    )
                )
            elif owner not in {"harness", "generated", "student"}:
                issues.append(
                    _issue(
                        "project_contract.context_files",
                        f"context file {normalized!r} has no deterministic owner",
                        "set provided_by to harness, generated, or student and satisfy that ownership contract",
                    )
                )

        accepted_suffixes = {
            str(value).casefold() for value in route_rule.get("answer_suffixes") or []
        }
        for item in contract.get("answer_files") or []:
            path = str(item.get("path") if isinstance(item, dict) else item)
            declared_suffixes = {
                str(value).casefold()
                for value in (
                    (item.get("allowed_suffixes") or []) if isinstance(item, dict) else []
                )
            }
            if "<" not in path and "{" not in path:
                declared_suffixes.add(_suffix(path))
            invalid = sorted(
                value for value in declared_suffixes if value and value not in accepted_suffixes
            )
            if invalid:
                issues.append(
                    _issue(
                        "project_contract.answer_files",
                        f"answer file {path!r} uses suffixes unsupported by route {route!r}: {invalid}",
                        f"use only {sorted(accepted_suffixes)} or select a route that materializes the requested file type",
                    )
                )

        route_max = int(route_rule.get("max_files") or 0)
        contract_max = int(contract.get("max_files") or len(answer_paths) or 0)
        if route_max and contract_max > route_max:
            issues.append(
                _issue(
                    "project_contract.max_files",
                    f"max_files={contract_max} exceeds route {route!r} limit {route_max}",
                    f"set max_files to at most {route_max}",
                )
            )
        if contract_max and len(answer_paths) > contract_max:
            issues.append(
                _issue(
                    "project_contract.answer_files",
                    f"{len(answer_paths)} answer files exceed max_files={contract_max}",
                    "raise max_files within the route limit or reduce the student file set",
                )
            )

        serialized_scope = json.dumps(
            {
                "scenario": blueprint.get("scenario"),
                "required_commands": blueprint.get("required_commands"),
                "required_solution_elements": blueprint.get("required_solution_elements"),
                "forbidden_assumptions": blueprint.get("forbidden_assumptions"),
                "oracle": blueprint.get("oracle"),
            },
            ensure_ascii=False,
        )
        for pattern in VIRTUAL_CONTEXT_PATTERNS.get(route, ()):
            if re.search(pattern, serialized_scope, re.IGNORECASE):
                if route == "verilator":
                    repair = (
                        "rewrite the task as pure SystemVerilog: student-owned "
                        "answer.sv plus an SV testbench (tb_*/ *_tb with $finish "
                        "and PASS marker); if the evidence only supports a C++ "
                        "harness or DPI, skip this job instead"
                    )
                else:
                    repair = (
                        "move the wrapper or testbench into answer_files and use "
                        "the real route capabilities"
                    )
                issues.append(
                    _issue(
                        "project_contract",
                        f"route {route!r} describes virtual harness code matching {pattern!r}",
                        repair,
                    )
                )
        declared_names = {
            _basename(path)
            for path in [
                *context_paths,
                *answer_paths,
                *output_paths,
                *(str(path) for path in route_rule.get("generated_files") or []),
                *(str(path) for path in route_rule.get("validator_files") or []),
            ]
        }
        referenced_names = {
            _basename(match.group(1)) for match in FILE_REF_RE.finditer(serialized_scope)
        }
        referenced_names.update(
            match.group(0).casefold() for match in BARE_FILE_RE.finditer(serialized_scope)
        )
        undeclared = sorted(referenced_names - declared_names)
        if undeclared:
            issues.append(
                _issue(
                    "project_contract",
                    f"Blueprint references files with no declared source: {undeclared}",
                    "declare each file as a student answer, a real fixture input, a generated file, or an output artifact",
                )
            )

    unique = []
    seen = set()
    for issue in issues:
        key = (issue["field"], issue["issue"])
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    return unique
