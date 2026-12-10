from __future__ import annotations

import json
import re
from typing import Any, Protocol

from .sandbox_execution import execute_sandbox_with_retry


OFFICIAL_REVISION = "ae1fb905860bcfcc9a6c439795911266414274ff"
RESULT_MARKER = "__ZHIMAN_PICBENCH_RESULT__="


class SandboxAdapter(Protocol):
    def execute_code_in_sandbox(
        self, *, code: str, timeout: int, language: str
    ) -> dict[str, Any]: ...


def validate_case(case: dict[str, Any]) -> None:
    if not isinstance(case.get("id"), str) or not case["id"]:
        raise ValueError("PICBench case id is missing")
    input_value = case.get("input", {})
    if not isinstance(input_value.get("prompt"), str):
        raise ValueError("PICBench prompt is missing")
    if not isinstance(input_value.get("system_prompt"), str):
        raise ValueError("PICBench system prompt is missing")
    if not isinstance(input_value.get("example_prompt"), str):
        raise ValueError("PICBench example prompt is missing")
    if not isinstance(input_value.get("example_response"), str):
        raise ValueError("PICBench example response is missing")
    oracle = case.get("oracle", {})
    if not isinstance(oracle.get("reference_netlist"), dict):
        raise ValueError("PICBench reference netlist is missing")
    golden = oracle.get("golden_response")
    if not isinstance(golden, dict) or not golden:
        raise ValueError("PICBench golden response is missing")
    if not all(isinstance(key, str) and isinstance(value, list) for key, value in golden.items()):
        raise ValueError("PICBench golden response is invalid")
    if not isinstance(oracle.get("devices_py"), str) or "import sax" not in oracle["devices_py"]:
        raise ValueError("PICBench device models are missing")


def extract_json(prediction: str) -> str:
    result_match = re.search(
        r"<result>\s*\n(.*?)(?:\n\s*</result>)?\s*$",
        prediction,
        flags=re.DOTALL | re.IGNORECASE,
    )
    return result_match.group(1).strip() if result_match else ""


_EVALUATOR = r'''
import json
import traceback
from pathlib import Path

from jax import config

config.update("jax_enable_x64", True)

import jax.numpy as jnp
import numpy as np
import sax

RESULT_MARKER = "__ZHIMAN_PICBENCH_RESULT__="

def finish(passed, classification, message=""):
    print(RESULT_MARKER + json.dumps({
        "passed": passed,
        "classification": classification,
        "message": message[:500],
    }, separators=(",", ":")))

try:
    candidate = json.loads(Path("candidate.json").read_text(encoding="utf-8"))
except Exception as error:
    finish(False, "invalid_json", str(error))
    raise SystemExit(0)

try:
    golden_response = json.loads(Path("golden_response.json").read_text(encoding="utf-8"))
    sax.backends.circuit_backends["default"] = sax.backends.circuit_backends["fg"]
    namespace = {}
    exec(compile(Path("devices.py").read_text(encoding="utf-8"), "devices.py", "exec"), namespace)
    models = {key: namespace[value] for key, value in candidate["models"].items()}
except KeyError as error:
    finish(False, "invalid_model", str(error))
    raise SystemExit(0)
except Exception as error:
    finish(False, "invalid_schema", str(error))
    raise SystemExit(0)

try:
    design, _ = sax.circuit(netlist=candidate["netlist"], models=models, backend="fg")
    wavelength = jnp.linspace(1.51, 1.59, 1000)
    response = design(wl=wavelength)
    ports = candidate["netlist"]["ports"]
    inputs = [key for key in ports if key.startswith("I")]
    outputs = [key for key in ports if key.startswith("O")]
    result = [(abs(response[input_port, output_port]) ** 2).tolist()
              for input_port in inputs for output_port in outputs]
    golden = list(golden_response.values())
    if len(result) != len(golden):
        finish(False, "wrong_port_count", f"got {len(result)} transfer paths, expected {len(golden)}")
    else:
        normalized_result = {tuple(np.round(value, 10)) for value in result}
        normalized_golden = {tuple(np.round(value, 10)) for value in golden}
        if normalized_result == normalized_golden:
            finish(True, "passed")
        else:
            finish(False, "functional_error")
except Exception as error:
    finish(False, "verifier_error", str(error))
'''


_SANDBOX = r'''
import json
from pathlib import Path
import subprocess
import tempfile

RESULT_MARKER = "__ZHIMAN_PICBENCH_RESULT__="

def run(candidate, oracle, evaluator, timeout):
    root = Path(tempfile.mkdtemp(prefix="picbench-"))
    (root / "candidate.json").write_text(candidate, encoding="utf-8")
    (root / "golden_response.json").write_text(
        json.dumps(oracle["golden_response"], separators=(",", ":")), encoding="utf-8"
    )
    (root / "devices.py").write_text(oracle["devices_py"], encoding="utf-8")
    (root / "evaluate.py").write_text(evaluator, encoding="utf-8")
    completed = subprocess.run(
        ["python3", "evaluate.py"], cwd=root, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        timeout=timeout, check=False,
    )
    output = completed.stdout or ""
    for line in reversed(output.splitlines()):
        if line.startswith(RESULT_MARKER):
            result = json.loads(line[len(RESULT_MARKER):])
            result["return_code"] = completed.returncode
            return result
    return {"passed": False, "classification": "missing_result", "return_code": completed.returncode,
            "message": output[-500:]}
'''


def build_sandbox_script(case: dict[str, Any], candidate: str, timeout: int) -> str:
    validate_case(case)
    return (
        _SANDBOX
        + "\ntry:\n"
        + f"    _result = run({candidate!r}, {case['oracle']!r}, {_EVALUATOR!r}, {timeout!r})\n"
        + "except subprocess.TimeoutExpired:\n"
        + "    _result = {'passed': False, 'classification': 'timeout'}\n"
        + "except Exception as _error:\n"
        + "    _result = {'passed': False, 'classification': 'sandbox_harness_error', "
        + "'message': str(_error)[:500]}\n"
        + f"print({RESULT_MARKER!r} + json.dumps(_result, separators=(',', ':')))\n"
    )


def parse_sandbox_result(output: str) -> dict[str, Any]:
    for line in reversed(output.splitlines()):
        if line.startswith(RESULT_MARKER):
            result = json.loads(line[len(RESULT_MARKER) :])
            if isinstance(result, dict) and isinstance(result.get("passed"), bool):
                return result
    raise ValueError("PICBench sandbox result marker is missing")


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
    return bool(result["passed"]), {
        key: result[key]
        for key in ("classification", "message", "return_code")
        if key in result
    }
