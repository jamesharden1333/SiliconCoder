"""Infer and normalize file metadata used by task planners."""

from __future__ import annotations

# Keep flat imports and both CLI entry paths working after functional grouping.
import sys as _layout_sys
from pathlib import Path as _LayoutPath
_layout_src = str(_LayoutPath(__file__).resolve().parents[1])
if _layout_src not in _layout_sys.path:
    _layout_sys.path.insert(0, _layout_src)

import ast
import re
from pathlib import Path
from typing import Any


LANGUAGE_BY_SUFFIX = {
    ".c": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "c_header",
    ".hh": "cpp_header",
    ".hpp": "cpp_header",
    ".hxx": "cpp_header",
    ".py": "python",
    ".rb": "ruby",
    ".sv": "systemverilog",
    ".svh": "systemverilog",
    ".v": "verilog",
    ".vh": "verilog",
    ".vhd": "vhdl",
    ".vhdl": "vhdl",
    ".tcl": "tcl",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".drc": "drc_dsl",
    ".lydrc": "drc_dsl",
    ".go": "go",
    ".java": "java",
    ".js": "javascript",
    ".jsx": "javascript",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".lua": "lua",
    ".php": "php",
    ".rs": "rust",
    ".ts": "typescript",
    ".tsx": "typescript",
}

LANGUAGE_BY_NAME = {
    "build": "starlark",
    "cmakelists.txt": "cmake",
    "dockerfile": "dockerfile",
    "makefile": "make",
    "workspace": "starlark",
}

TEST_MARKERS = {
    "case", "cases", "fixture", "fixtures", "regress", "regression", "tb",
    "test", "testbench", "tests", "unittest", "unittests",
}
NEGATIVE_MARKERS = {
    "bad", "diagnostic", "diagnostics", "error", "errors", "fail", "failure",
    "illegal", "invalid", "negative",
}
PARSER_MARKERS = {"ast", "lexer", "parse", "parser", "parsing", "syntax", "token", "tokens"}
BUILD_MARKERS = {"build", "ci", "cmake", "configure", "docker", "make", "setup"}
GENERATED_MARKERS = ("generated file", "automatically generated", "do not edit")
WEB_LANGUAGES = {"javascript", "typescript"}
C_STYLE_LANGUAGES = {
    "c", "cpp", "c_header", "cpp_header", "go", "java", "javascript",
    "kotlin", "php", "rust", "systemverilog", "typescript", "verilog",
}


def _path_tokens(file_path: str) -> set[str]:
    return {token for token in re.split(r"[^a-z0-9]+", file_path.casefold()) if token}


def infer_language(file_path: str) -> str:
    path = Path(file_path)
    return LANGUAGE_BY_NAME.get(path.name.casefold(), LANGUAGE_BY_SUFFIX.get(path.suffix.casefold(), "unknown"))


def normalize_file_role(file_role: str) -> str:
    return file_role.strip().casefold().replace("-", "_")


def _without_c_style_comments(source: str) -> str:
    lines: list[str] = []
    in_block = False
    for line in source.splitlines():
        output: list[str] = []
        index = 0
        while index < len(line):
            if in_block:
                end = line.find("*/", index)
                if end < 0:
                    index = len(line)
                    continue
                in_block = False
                index = end + 2
                continue
            block = line.find("/*", index)
            slash = line.find("//", index)
            if slash >= 0 and (block < 0 or slash < block):
                output.append(line[index:slash])
                break
            if block < 0:
                output.append(line[index:])
                break
            output.append(line[index:block])
            end = line.find("*/", block + 2)
            if end < 0:
                in_block = True
                index = len(line)
            else:
                index = end + 2
        lines.append("".join(output))
    return "\n".join(lines)


def _significant_lines(source: str, language: str) -> int:
    cleaned = _without_c_style_comments(source) if language in C_STYLE_LANGUAGES else source
    count = 0
    for line in cleaned.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if language == "vhdl" and stripped.startswith("--"):
            continue
        if language in {"python", "ruby", "shell", "tcl"} and stripped.startswith("#"):
            continue
        count += 1
    return count


def _python_behavior(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = [
            statement
            for statement in node.body
            if not isinstance(statement, ast.Pass)
            and not (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            )
        ]
        if body:
            return ["source contains a Python function or method with executable statements"]
    return []


def _behavioral_evidence(language: str, file_role: str, source: str) -> list[str]:
    if file_role == "pcell" and re.search(r"\bproduce_impl\s*\(", source):
        return ["source implements a PCell production method"]
    if file_role == "drc_rule":
        return ["source contains executable DRC rule expressions"]
    if language == "python":
        return _python_behavior(source)
    if language == "ruby" and re.search(r"(?m)^\s*def\s+[A-Za-z_]", source):
        return ["source contains a Ruby method implementation"]
    if language in {"systemverilog", "verilog"}:
        if re.search(r"\b(always(?:_ff|_comb|_latch)?|assign|generate)\b", source, re.IGNORECASE):
            return ["source contains HDL procedural, continuous, or generate logic"]
        if re.search(
            r"(?m)^\s*(?!module\b|interface\b|package\b)(?:[A-Za-z_$][\w$]*::)?"
            r"[A-Za-z_$][\w$]*(?:\s*#\s*\([^;]*\))?\s+[A-Za-z_$][\w$]*\s*\(",
            source,
            re.IGNORECASE,
        ):
            return ["source contains structural HDL instance logic"]
        return []
    if language == "vhdl" and re.search(
        r"\b(process\s*\(|port\s+map\b|function\b[\s\S]*?\bbegin\b|procedure\b[\s\S]*?\bbegin\b)|<=",
        source,
        re.IGNORECASE,
    ):
        return ["source contains VHDL process, concurrent, or subprogram logic"]
    patterns = {
        "c": r"(?m)^\s*[\w:<>~*&]+(?:\s+[\w:<>~*&]+)+\s*\([^;{}]*\)\s*\{",
        "cpp": r"(?m)^\s*[\w:<>~*&]+(?:\s+[\w:<>~*&]+)+\s*\([^;{}]*\)[^{;]*\{",
        "go": r"(?m)^\s*func\s+(?:\([^)]*\)\s*)?[A-Za-z_]\w*\s*\(",
        "java": (
            r"(?m)^\s*(?:public|protected|private|static|final|synchronized|native|abstract|\s)+"
            r"[\w<>,?\[\]]+\s+[A-Za-z_]\w*\s*\([^;]*\)\s*\{"
        ),
        "javascript": r"\bfunction\s+[A-Za-z_$]|(?:=>\s*\{|\bclass\s+[A-Za-z_$])",
        "typescript": r"\bfunction\s+[A-Za-z_$]|(?:=>\s*\{|\bclass\s+[A-Za-z_$])",
        "rust": r"(?m)^\s*(?:pub\s+)?(?:async\s+)?fn\s+[A-Za-z_]\w*\s*\(",
        "kotlin": r"(?m)^\s*(?:public|private|protected|internal|suspend|override|open|\s)*fun\s+[A-Za-z_]",
        "lua": r"(?m)^\s*(?:local\s+)?function\s+[A-Za-z_]",
        "php": r"(?m)^\s*(?:public|private|protected|static|final|abstract|\s)*function\s+[A-Za-z_]",
        "c_header": r"(?m)^\s*[\w:<>~*&]+(?:\s+[\w:<>~*&]+)+\s*\([^;{}]*\)\s*\{",
        "cpp_header": r"(?m)^\s*[\w:<>~*&]+(?:\s+[\w:<>~*&]+)+\s*\([^;{}]*\)[^{;]*\{",
    }
    pattern = patterns.get(language)
    if pattern and re.search(pattern, source):
        return [f"source contains a {language} function or method implementation"]
    return []


def source_profile(language: str, file_role: str, source: str) -> dict[str, Any]:
    evidence = _behavioral_evidence(language, file_role, source)
    return {
        "total_lines": len(source.splitlines()) or 1,
        "nonblank_lines": sum(1 for line in source.splitlines() if line.strip()),
        "significant_lines": _significant_lines(source, language),
        "has_behavioral_logic": bool(evidence),
        "behavioral_evidence": evidence,
    }


def _role_from_source(file_path: str, language: str, source: str) -> tuple[str, str, list[str]]:
    tokens = _path_tokens(file_path)
    lower_source = source.casefold()
    test_like = bool(tokens & TEST_MARKERS) or Path(file_path).stem.casefold().startswith("test_")

    if any(marker in lower_source[:2000] for marker in GENERATED_MARKERS):
        return "generated_source", "high", ["source header marks the file as generated"]
    if language in WEB_LANGUAGES and {"docs", "html"}.issubset(tokens):
        return "generated_source", "medium", ["path identifies a rendered documentation web asset"]
    if test_like and tokens & NEGATIVE_MARKERS:
        return "negative_test", "high", ["test path contains an expected-failure marker"]
    if test_like and tokens & PARSER_MARKERS:
        return "parser_fixture", "medium", ["test path identifies a parser or syntax fixture"]
    if language == "drc_dsl":
        return "drc_rule", "high", ["file uses a DRC rule language extension"]
    if language in {"cmake", "make", "starlark", "dockerfile"}:
        return "build_configuration", "high", ["file name identifies build configuration"]

    if language in {"systemverilog", "verilog"}:
        if re.search(r"\binterface\s+[a-z_$]", source, re.IGNORECASE):
            return "hdl_interface", "high", ["source declares an HDL interface"]
        if re.search(r"\bpackage\s+[a-z_$]", source, re.IGNORECASE):
            return "hdl_package", "high", ["source declares an HDL package"]
        simulation_evidence = re.search(r"\$(finish|fatal|monitor|dumpvars)\b", source)
        rtl_evidence = re.search(r"\b(always(?:_ff|_comb|_latch)?|assign|generate)\b", source, re.IGNORECASE)
        if simulation_evidence:
            return "hdl_testbench", "high", ["simulation system tasks indicate a testbench"]
        if re.search(r"\b(assert|assume|cover)\s+property\b|\bproperty\s+[a-z_$]", source, re.IGNORECASE):
            return "assertion", "medium", ["source contains concurrent assertion constructs"]
        if re.search(r"\bmodule\s+[a-z_$]", source, re.IGNORECASE) and (rtl_evidence or not test_like):
            return "rtl_module", "high", ["source declares an HDL module"]
        if test_like:
            return "hdl_testbench", "medium", ["test path and HDL structure indicate a testbench"]
        if re.search(r"\bmodule\s+[a-z_$]", source, re.IGNORECASE):
            return "rtl_module", "high", ["source declares an HDL module"]
        if Path(file_path).suffix.casefold() in {".svh", ".vh"}:
            return "hdl_include", "medium", ["file is an HDL include file"]

    if language == "vhdl":
        if re.search(r"\bassert\b.*\bseverity\b", source, re.IGNORECASE):
            return "hdl_testbench", "high", ["assertion structure indicates a VHDL testbench"]
        if re.search(r"\bpackage(?:\s+body)?\s+[a-z]", source, re.IGNORECASE):
            return "hdl_package", "high", ["source declares a VHDL package"]
        if re.search(r"\bentity\s+[a-z]", source, re.IGNORECASE) and (
            re.search(r"\barchitecture\s+[a-z]", source, re.IGNORECASE) or not test_like
        ):
            return "rtl_module", "high", ["source declares a VHDL entity"]
        if test_like:
            return "hdl_testbench", "medium", ["test path identifies a VHDL testbench"]

    if language in {"python", "ruby"}:
        if "pcell" in lower_source and ("produce_impl" in lower_source or "declarationhelper" in lower_source):
            return "pcell", "high", ["source implements a parameterized layout cell"]
        if test_like and "generator" in tokens:
            return "test_generator", "high", ["test path identifies a generator"]
        if test_like:
            return "test_implementation", "medium", ["path identifies executable test code"]
        if "scripts" in tokens or "tools" in tokens:
            return "automation_script", "medium", ["path identifies an automation script"]

    if language in {"tcl", "shell"}:
        if tokens & BUILD_MARKERS:
            return "build_configuration", "medium", ["script path identifies build or CI orchestration"]
        return "automation_script", "medium", ["language is primarily used for command automation"]

    if language in {"c_header", "cpp_header"}:
        if _behavioral_evidence(language, "implementation", source):
            return "implementation", "medium", ["header contains inline or template implementation"]
        return "library_interface", "medium", ["header file primarily exposes declarations or inline implementation"]
    if test_like:
        return "test_implementation", "medium", ["path identifies executable test code"]
    if language != "unknown":
        return "implementation", "low", ["recognized source language with no stronger role evidence"]
    return "unknown", "low", ["language and file role could not be inferred"]


def default_test_intent(file_role: str) -> str:
    file_role = normalize_file_role(file_role)
    if file_role in {"negative_parser_test", "negative_test"}:
        return "expected_failure"
    if file_role in {
        "assertion", "generator", "hdl_testbench", "parser_fixture", "test",
        "test_generator", "test_implementation", "testbench",
    }:
        return "expected_success"
    if file_role == "unknown":
        return "unknown"
    return "not_a_test"


def _dependencies(metadata: dict[str, Any]) -> list[Any]:
    dependencies = metadata.get("dependencies", [])
    return dependencies if isinstance(dependencies, list) else []


def _build_context(metadata: dict[str, Any], dependencies: list[Any]) -> dict[str, Any]:
    supplied = metadata.get("build_context")
    context = dict(supplied) if isinstance(supplied, dict) else {}
    required = context.get("required_dependencies")
    if not isinstance(required, list):
        required = [
            dependency.get("resolved_path") or dependency.get("name")
            for dependency in dependencies
            if isinstance(dependency, dict) and (dependency.get("resolved_path") or dependency.get("name"))
        ]
    return {
        "build_system": context.get("build_system", "unknown"),
        "compile_command": context.get("compile_command"),
        "test_command": context.get("test_command"),
        "required_dependencies": required,
    }


def file_context(file_path: str, source: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    metadata = metadata or {}
    inferred_language = infer_language(file_path)
    supplied_language = metadata.get("language")
    language = (
        supplied_language.strip().casefold()
        if isinstance(supplied_language, str) and supplied_language.strip()
        else inferred_language
    )
    inferred_role, inferred_confidence, evidence = _role_from_source(file_path, language, source)

    supplied_role = metadata.get("file_role")
    if isinstance(supplied_role, str) and supplied_role.strip():
        file_role = normalize_file_role(supplied_role)
        supplied_origin = metadata.get("role_origin")
        role_origin = supplied_origin if supplied_origin in {"inferred", "provided"} else "provided"
        supplied_evidence = metadata.get("role_evidence")
        evidence = supplied_evidence if isinstance(supplied_evidence, list) else []
        evidence = evidence or ["file role supplied by upstream metadata"]
        role_confidence = metadata.get("role_confidence") or "high"
    else:
        file_role = inferred_role
        role_origin = "inferred"
        role_confidence = inferred_confidence

    supplied_intent = metadata.get("test_intent")
    test_intent = (
        supplied_intent
        if isinstance(supplied_intent, str) and supplied_intent
        else default_test_intent(file_role)
    )
    dependencies = _dependencies(metadata)
    return {
        "language": language,
        "file_role": file_role,
        "test_intent": test_intent,
        "role_origin": role_origin,
        "role_confidence": role_confidence,
        "role_evidence": evidence,
        "dependencies": dependencies,
        "build_context": _build_context(metadata, dependencies),
        "source_profile": source_profile(language, file_role, source),
    }
