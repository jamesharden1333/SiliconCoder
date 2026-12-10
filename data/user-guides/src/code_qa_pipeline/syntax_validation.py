"""Parse candidate files in the pinned workload image without executing them."""

import os
import subprocess
import time
from pathlib import Path

from .utils import atomic_write_json


def verify_syntax(source: Path, output: Path, image: str, timeout: int) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    suffix = source.suffix.lower()
    if suffix in {".rb", ".drc", ".lvs"}:
        interpreter = "ruby"
        args = ["-c", "/candidate" + suffix]
    elif suffix == ".py":
        interpreter = "python3"
        args = ["-c", "import tokenize; p='/candidate.py'; "
                "f=tokenize.open(p); compile(f.read(), p, 'exec', dont_inherit=True)"]
    else:
        raise ValueError(f"Syntax-only validation does not support {suffix!r}")
    command = [
        "docker", "run", "--rm", "--pull=never", "--platform", "linux/amd64",
        "--network", "none", "--read-only", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges", "--pids-limit", "64",
        "--memory", "1g", "--cpus", "2", "--user", f"{os.getuid()}:{os.getgid()}",
        "--entrypoint", interpreter, "--mount",
        f"type=bind,source={source.resolve()},target=/candidate{suffix},readonly",
        image, *args,
    ]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    diagnostics = completed.stderr + completed.stdout
    syntax_error = completed.returncode != 0 and (
        "syntax error" in diagnostics.lower()
        or "SyntaxError:" in diagnostics
        or "IndentationError:" in diagnostics
        or "TabError:" in diagnostics
    )
    passed = completed.returncode == 0
    failure = None if passed else {
        "category": "code_error" if syntax_error else "infrastructure_error",
        "domain": "answer" if syntax_error else "environment",
        "type": "syntax_error" if syntax_error else "syntax_validator_unavailable",
        "summary": diagnostics.strip()[-4000:] or "Syntax validator failed.",
        "evidence": [diagnostics.strip()[-4000:] or str(completed.returncode)],
        "retryable": False,
        "responsible_party": "answer" if syntax_error else "validator",
        "recommended_route": "repair_answer" if syntax_error else "infrastructure_blocked",
    }
    result = {
        "schema": "zhiman.eval/software-validation-result/1.2",
        "software": "klayout-runset", "status": "succeeded" if passed else "failed",
        "exit_code": completed.returncode, "validation_level": "syntax_only",
        "semantic_validation": "not_performed", "execution_performed": False,
        "image": image, "duration_ms": round((time.monotonic() - started) * 1000),
        "failure": failure, "errors": [] if passed else [failure],
        "summary": {"total": 1, "passed": int(passed), "failed": int(not passed)},
    }
    (output / "syntax.log").write_text(diagnostics, encoding="utf-8")
    atomic_write_json(output / "result.json", result)
    return result
