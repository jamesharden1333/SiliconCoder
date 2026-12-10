from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any, Protocol

from .sandbox_execution import execute_sandbox_with_retry


OFFICIAL_SOURCE_REVISION = "8e894cf74414ab1eaea1e2b4e80a02f123df07b6"
OFFICIAL_DATASET_REVISION = "5b807d945f6a99aa645f7e43a64a2115e281b4bf"
RESULT_MARKER = "__ZHIMAN_CVDP_RESULT__="


class SandboxAdapter(Protocol):
    def execute_code_in_sandbox(
        self, *, code: str, timeout: int, language: str
    ) -> dict[str, Any]: ...


def extract_systemverilog(model_output: str) -> str:
    """Extract all HDL fences, preserving multi-file responses as one source."""
    blocks = re.findall(
        r"```(?:systemverilog|sv|verilog)?\s*\n(.*?)```",
        model_output,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if blocks:
        return "\n\n".join(block.strip() for block in blocks if block.strip()).strip()
    return model_output.strip()


def _validate_relative_path(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"unsafe CVDP bundle path: {value!r}")
    return path.as_posix()


def validate_case(case: dict[str, Any]) -> None:
    if not isinstance(case.get("id"), str) or not case["id"]:
        raise ValueError("CVDP case id is missing")
    input_context = case.get("input", {}).get("context", {})
    output_context = case.get("output", {}).get("context", {})
    harness_files = case.get("harness", {}).get("files", {})
    if not isinstance(input_context, dict) or not isinstance(output_context, dict):
        raise ValueError("CVDP context must be a file map")
    if not output_context:
        raise ValueError("CVDP case has no generated output file")
    if not isinstance(harness_files, dict) or "src/test_runner.py" not in harness_files:
        raise ValueError("CVDP case has no official test runner")
    for path, content in {**input_context, **output_context, **harness_files}.items():
        _validate_relative_path(str(path))
        if not isinstance(content, str):
            raise ValueError(f"CVDP bundle file is not text: {path!r}")


_SANDBOX_HARNESS = r'''
import json
import os
from pathlib import Path
import hashlib
import re
import subprocess
import sys
import tempfile

RESULT_MARKER = "__ZHIMAN_CVDP_RESULT__="

def safe_path(root, value):
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValueError("unsafe bundle path")
    destination = root / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination

def rewrite_path_value(value, root):
    value = value.replace("/code/", str(root) + "/")
    value = value.replace("/src/", str(root / "src") + "/")
    value = value.replace("/rundir/", str(root / "rundir") + "/")
    return value

def run_case(case, candidate, timeout):
    root = Path(tempfile.mkdtemp(prefix="cvdp-"))
    for path, content in case["input"].get("context", {}).items():
        safe_path(root, path).write_text(content, encoding="utf-8")
    outputs = list(case["output"]["context"])
    for index, path in enumerate(outputs):
        safe_path(root, path).write_text(candidate if index == 0 else "", encoding="utf-8")
    for path, content in case["harness"]["files"].items():
        safe_path(root, path).write_text(content, encoding="utf-8")

    env = os.environ.copy()
    env_file = root / "src/.env"
    if env_file.exists():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = rewrite_path_value(value.strip(), root)
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    cache = root / "rundir/harness/.cache"
    cache.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable, "-m", "pytest", "-s", "-v", "-o",
        "cache_dir=" + str(cache), str(root / "src/test_runner.py"),
    ]
    completed = subprocess.run(
        command,
        cwd=root,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
        check=False,
    )
    output = completed.stdout or ""
    passed = completed.returncode == 0
    summary = ""
    for line in reversed(output.splitlines()):
        if re.search(r"\b(?:passed|failed|error|errors)\b", line, re.IGNORECASE):
            summary = line.strip()
            break
    return {
        "passed": passed,
        "return_code": completed.returncode,
        "summary": summary[-500:],
        "output_bytes": len(output.encode("utf-8")),
        "output_sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
        "output_tail": output[-4000:],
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
    raise ValueError("CVDP sandbox result marker is missing")


def evaluate_in_sandbox(
    adapter: SandboxAdapter,
    candidate: str,
    case: dict[str, Any],
    *,
    timeout: int = 120,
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
            "return_code", "summary", "output_bytes", "output_sha256", "failure", "message"
        )
        if key in result
    }
    return bool(result["passed"]), details
