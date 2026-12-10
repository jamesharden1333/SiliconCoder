from __future__ import annotations

import hashlib
import base64
import json
import re
from pathlib import PurePosixPath
from typing import Any, Protocol

from .sandbox_execution import execute_sandbox_with_retry


RESULT_MARKER = "__ZHIMAN_FROZEN_HDL_RESULT__="


class SandboxAdapter(Protocol):
    def execute_code_in_sandbox(
        self, *, code: str, timeout: int, language: str
    ) -> dict[str, Any]: ...


def safe_relative_path(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"unsafe frozen HDL bundle path: {value!r}")
    return path.as_posix()


def validate_case(case: dict[str, Any]) -> None:
    if not isinstance(case.get("id"), str) or not case["id"]:
        raise ValueError("frozen HDL case id is missing")
    if not isinstance(case.get("subset"), str) or not case["subset"]:
        raise ValueError("frozen HDL subset is missing")
    if not isinstance(case.get("input", {}).get("prompt"), str):
        raise ValueError("frozen HDL prompt is missing")
    output = case.get("output", {})
    safe_relative_path(str(output.get("path", "")))
    if not isinstance(output.get("prefix", ""), str):
        raise ValueError("frozen HDL output prefix must be text")
    if not isinstance(output.get("suffix", ""), str):
        raise ValueError("frozen HDL output suffix must be text")
    if not isinstance(output.get("template_from_input", False), bool):
        raise ValueError("frozen HDL template_from_input must be boolean")
    if output.get("template_from_input"):
        safe_relative_path(str(output.get("reference_path", "")))
        if not isinstance(output.get("reference", ""), str):
            raise ValueError("frozen HDL template reference must be text")
        if not isinstance(output.get("reference_module_name", ""), str):
            raise ValueError("frozen HDL reference module name must be text")
    harness = case.get("harness", {})
    files = harness.get("files")
    binary_files = harness.get("binary_files", {})
    commands = harness.get("commands")
    if not isinstance(files, dict) or not files:
        raise ValueError("frozen HDL harness files are missing")
    if not isinstance(binary_files, dict):
        raise ValueError("frozen HDL binary files must be a mapping")
    if not isinstance(commands, list) or not commands:
        raise ValueError("frozen HDL harness commands are missing")
    for path, content in files.items():
        safe_relative_path(str(path))
        if not isinstance(content, str):
            raise ValueError(f"frozen HDL harness file is not text: {path!r}")
    for path, content in binary_files.items():
        safe_relative_path(str(path))
        if not isinstance(content, str):
            raise ValueError(f"frozen HDL binary file is not base64 text: {path!r}")
        base64.b64decode(content, validate=True)
    for command in commands:
        if not isinstance(command, list) or not command or not all(
            isinstance(part, str) and part for part in command
        ):
            raise ValueError("frozen HDL harness command must be a non-empty argv list")
    classifications = harness.get("command_classifications", [])
    if classifications and (
        not isinstance(classifications, list)
        or len(classifications) != len(commands)
        or not all(isinstance(value, str) and value for value in classifications)
    ):
        raise ValueError("frozen HDL command classifications are invalid")
    success_regex = harness.get("success_regex")
    if success_regex is not None:
        if not isinstance(success_regex, str) or len(success_regex) > 500:
            raise ValueError("frozen HDL success regex is invalid")
        re.compile(success_regex)


_SANDBOX_HARNESS = r'''
import hashlib
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

RESULT_MARKER = "__ZHIMAN_FROZEN_HDL_RESULT__="

def safe_path(root, value):
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError("unsafe bundle path")
    destination = root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination

def run_case(case, candidate, timeout):
    root = Path(tempfile.mkdtemp(prefix="frozen-hdl-"))
    for path, content in case["harness"]["files"].items():
        safe_path(root, path).write_text(content, encoding="utf-8")
    for path, content in case["harness"].get("binary_files", {}).items():
        safe_path(root, path).write_bytes(base64.b64decode(content, validate=True))
    output = case["output"]
    if output.get("template_from_input"):
        marker_pattern = re.compile(
            r"//\s*>>>\s*Module Implementation Begin.*?//\s*<<<\s*Module Implementation End",
            flags=re.DOTALL | re.IGNORECASE,
        )
        template = case["input"]["prompt"]
        if len(marker_pattern.findall(template)) != 1:
            raise ValueError("frozen HDL template marker count is not one")
        candidate_text = marker_pattern.sub(lambda _: candidate, template)
        module_name = output.get("reference_module_name")
        if module_name:
            module_pattern = re.compile(
                r"\bmodule\s+" + re.escape(module_name)
                + r"\b.*?//\s*>>>\s*Module Implementation Begin.*?"
                + r"//\s*<<<\s*Module Implementation End\s*endmodule\b",
                flags=re.DOTALL | re.IGNORECASE,
            )
            if len(module_pattern.findall(template)) != 1:
                raise ValueError("frozen HDL reference module count is not one")
            reference_text = module_pattern.sub(lambda _: output["reference"], template)
        else:
            reference_text = marker_pattern.sub(lambda _: output["reference"], template)
        safe_path(root, output["path"]).write_text(candidate_text, encoding="utf-8")
        safe_path(root, output["reference_path"]).write_text(reference_text, encoding="utf-8")
    else:
        safe_path(root, output["path"]).write_text(
            output.get("prefix", "") + candidate + output.get("suffix", ""),
            encoding="utf-8",
        )
    combined = []
    return_codes = []
    failure = None
    for command in case["harness"]["commands"]:
        completed = subprocess.run(
            command,
            cwd=root,
            env=os.environ.copy(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        output_text = completed.stdout or ""
        combined.append(output_text)
        return_codes.append(completed.returncode)
        if completed.returncode != 0:
            classifications = case["harness"].get("command_classifications", [])
            failure = classifications[len(return_codes) - 1] if classifications else "verifier_error"
            if re.search(r"(?:^|\n).*?(?:syntax error|I give up\.)", output_text, flags=re.IGNORECASE):
                failure = "compile_error"
            break
    transcript = "\n".join(combined)
    success_regex = case["harness"].get("success_regex")
    regex_passed = success_regex is None or re.search(
        success_regex, transcript, flags=re.MULTILINE
    ) is not None
    if failure is None and not regex_passed:
        failure = "functional_error"
    passed = len(return_codes) == len(case["harness"]["commands"])
    passed = passed and all(code == 0 for code in return_codes) and regex_passed
    return {
        "passed": passed,
        "return_codes": return_codes,
        "success_regex_matched": regex_passed,
        "output_bytes": len(transcript.encode("utf-8")),
        "output_sha256": hashlib.sha256(transcript.encode("utf-8")).hexdigest(),
        "output_tail": transcript[-4000:],
        "failure": failure,
    }
'''


def build_sandbox_script(case: dict[str, Any], candidate: str, timeout: int) -> str:
    validate_case(case)
    return (
        _SANDBOX_HARNESS
        + "\ntry:\n"
        + f"    _result = run_case({case!r}, {candidate!r}, {timeout!r})\n"
        + "except subprocess.TimeoutExpired:\n"
        + "    _result = {'passed': False, 'failure': 'timeout'}\n"
        + "except Exception as _error:\n"
        + "    _result = {'passed': False, 'failure': type(_error).__name__, "
        + "'message': str(_error)[:500]}\n"
        + f"print({RESULT_MARKER!r} + json.dumps(_result, separators=(',', ':')))\n"
    )


def parse_sandbox_result(output: str) -> dict[str, Any]:
    for line in reversed(output.splitlines()):
        if line.startswith(RESULT_MARKER):
            value = json.loads(line[len(RESULT_MARKER) :])
            if isinstance(value, dict) and isinstance(value.get("passed"), bool):
                return value
    raise ValueError("frozen HDL sandbox result marker is missing")


def evaluate_in_sandbox(
    adapter: SandboxAdapter,
    candidate: str,
    case: dict[str, Any],
    *,
    timeout: int = 60,
) -> tuple[bool, dict[str, Any]]:
    response = execute_sandbox_with_retry(
        adapter,
        code=build_sandbox_script(case, candidate, timeout),
        timeout=timeout + 30,
        language="python",
    )
    result = parse_sandbox_result(str(response.get("output", "")))
    details = {
        key: result[key]
        for key in (
            "return_codes",
            "success_regex_matched",
            "output_bytes",
            "output_sha256",
            "failure",
            "message",
        )
        if key in result and result[key] is not None
    }
    return bool(result["passed"]), details


def transcript_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
