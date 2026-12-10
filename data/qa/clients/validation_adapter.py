"""Config-driven Code Validation adapter.

The pipeline never names a host, a software, or a fixture. It loads a policy
config (software → validate.sh + materialize type) and an adapter config
(how to reach a workspace and where workload_root is), then runs:

    cd {workload_root} && ./{validate_sh} {input} --output {output}

Materializers are generic: overlay_tree, files_dir, single_file, run_plan_dir.
Software-specific trees, suffixes, and run.json templates live in config.
"""
from __future__ import annotations

import json
import hashlib
import os
import posixpath
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
FENCE_RE = re.compile(
    r"```(?:[\w.+-]*)[^\n]*filename=([^\s\n]+)[^\n]*\n(.*?)```",
    re.DOTALL,
)
# Some models emit the fence info line without the ``` markers, e.g. a bare
# "ruby filename=deck.rb" line whose content runs to the end of the answer.
BARE_INFO_RE = re.compile(
    r"^[ \t]*(?:[\w.+-]+[ \t]+)?filename=([^\s\n]+)[ \t]*\n(.*?)"
    r"(?=^[ \t]*(?:[\w.+-]+[ \t]+)?filename=|\Z)",
    re.MULTILINE | re.DOTALL,
)
POLICY_SCHEMA = "code-validation-v1"
ADAPTER_SCHEMA = "code-validation-adapters-v1"


class Workspace(Protocol):
    def mkdir_p(self, path: str) -> None: ...
    def rm_rf(self, path: str) -> None: ...
    def write_text(self, path: str, content: str) -> None: ...
    def read_text(self, path: str) -> str | None: ...
    def upload_tree(self, local: Path, dest: str) -> None: ...
    def copy_tree(self, src: str, dest: str) -> None: ...
    def run(self, command: str, timeout: int = 180) -> tuple[int, str, str]: ...
    def close(self) -> None: ...


@dataclass
class ValidationRequest:
    sample_id: str
    software: str
    files: dict[str, str]
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ValidationResult:
    passed: bool
    validate_rc: int
    validate_sh: str
    adapter: str
    error_text: str
    details: dict[str, Any]
    stdout_tail: str = ""
    stderr_tail: str = ""


class CodeValidationAdapter(Protocol):
    name: str

    def validate(self, request: ValidationRequest) -> ValidationResult: ...
    def close(self) -> None: ...


def load_config_mapping(path: Path) -> dict[str, Any]:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise ValueError(
                f"{path} is YAML; install PyYAML or pass a .json adapter config"
            ) from exc
        value = yaml.safe_load(text)
    else:
        value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain an object")
    return expand_env(value)


def expand_env(value: Any) -> Any:
    if isinstance(value, str):
        def replace(match: re.Match[str]) -> str:
            return os.environ.get(match.group(1), "")

        return ENV_RE.sub(replace, value)
    if isinstance(value, list):
        return [expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item) for key, item in value.items()}
    return value


def load_code_validation_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    value = load_config_mapping(config_path)
    if value.get("schema_version") != POLICY_SCHEMA:
        raise ValueError(
            f"unsupported schema_version in {config_path}: "
            f"{value.get('schema_version')!r}"
        )
    software = value.get("software")
    if not isinstance(software, dict) or not software:
        raise ValueError(f"{config_path} needs a non-empty software object")
    for name, spec in software.items():
        if not isinstance(spec, dict) or not spec.get("validate_sh"):
            raise ValueError(f"software.{name} needs validate_sh")
        materialize = spec.get("materialize")
        if not isinstance(materialize, dict) or not materialize.get("type"):
            raise ValueError(f"software.{name}.materialize.type is required")
    invoke = value.get("invoke")
    if not isinstance(invoke, dict) or not invoke.get("command"):
        raise ValueError(f"{config_path} needs invoke.command")
    return value


def load_adapter_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    value = load_config_mapping(config_path)
    if value.get("schema_version") != ADAPTER_SCHEMA:
        raise ValueError(
            f"unsupported schema_version in {config_path}: "
            f"{value.get('schema_version')!r}"
        )
    adapters = value.get("adapters")
    if not isinstance(adapters, dict) or not adapters:
        raise ValueError(f"{config_path} needs a non-empty adapters object")
    active = str(value.get("active_adapter") or "")
    if not active or active not in adapters:
        known = ", ".join(sorted(adapters))
        raise ValueError(
            f"active_adapter {active!r} is not defined; known: {known}"
        )
    return value


def resolve_software(policy: dict[str, Any], software: str) -> tuple[str, dict[str, Any]]:
    table = policy["software"]
    if software in table:
        return software, table[software]
    needle = software.casefold()
    for name, spec in table.items():
        aliases = [name, *(spec.get("aliases") or [])]
        if any(str(item).casefold() == needle for item in aliases):
            return name, spec
    known = ", ".join(sorted(table))
    raise ValueError(f"no code-validation software entry for {software!r}; known: {known}")


def resolve_validate_sh(
    policy: dict[str, Any],
    adapter: dict[str, Any],
    software: str,
) -> str:
    _name, spec = resolve_software(policy, software)
    overrides = adapter.get("validate_sh")
    if isinstance(overrides, dict):
        for key, path in overrides.items():
            if str(key).casefold() == software.casefold():
                return str(path).replace("\\", "/")
    return str(spec["validate_sh"]).replace("\\", "/")


def extra_from_record(record: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    nested = record.get("code_validation_extra")
    if isinstance(nested, dict):
        extra.update(nested)
    blueprint = record.get("task_blueprint")
    if not isinstance(blueprint, dict):
        blueprint = record.get("blueprint")
    if isinstance(blueprint, dict):
        for key in ("project_contract", "context_files", "answer_contract"):
            value = blueprint.get(key)
            if isinstance(value, (dict, list)):
                extra[key] = value
        scenario = blueprint.get("scenario")
        contract = blueprint.get("project_contract")
        if isinstance(contract, dict) and "top" not in extra:
            match = re.search(r"--top\s+([A-Za-z_][A-Za-z0-9_$]*)", str(contract.get("entrypoint") or ""))
            if match:
                extra["top"] = match.group(1)
    else:
        scenario = None
    parameters = scenario.get("parameters") if isinstance(scenario, dict) else None
    if isinstance(parameters, dict):
        for key, value in parameters.items():
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                continue
            extra.setdefault(str(key), value)
    return extra


def build_project_manifest(
    request: ValidationRequest,
    *,
    input_path: str,
    work: str,
) -> dict[str, Any]:
    """Record the declared project world and student files for every run."""
    contract = request.extra.get("project_contract") or request.extra.get("answer_contract")
    if not isinstance(contract, dict):
        contract = {}
    context_files = contract.get("context_files") or request.extra.get("context_files") or []
    answer_files = contract.get("answer_files") or request.extra.get("answer_files") or []
    declared: list[dict[str, Any]] = []
    for source, values in (("fixture", context_files), ("student", answer_files)):
        if not isinstance(values, list):
            continue
        for item in values:
            if isinstance(item, str):
                path = item
                meta: dict[str, Any] = {}
            elif isinstance(item, dict):
                path = str(item.get("path") or "")
                meta = dict(item)
            else:
                continue
            if path:
                declared.append({"path": path, "source": source, **meta})
    for path, content in request.files.items():
        if not any(item.get("path") == path for item in declared):
            declared.append({"path": path, "source": "student"})
    for item in declared:
        if item["source"] == "student" and item["path"] in request.files:
            item["sha256"] = hashlib.sha256(request.files[item["path"]].encode("utf-8")).hexdigest()
    return {
        "schema": "zhiman.eval/project-manifest/1.0",
        "sample_id": request.sample_id,
        "software": request.software,
        "work": work,
        "input_path": input_path,
        "working_directory": contract.get("working_directory"),
        "entrypoint": contract.get("entrypoint"),
        "files": declared,
    }


def serialize_validation_result(result: ValidationResult) -> dict[str, Any]:
    return {
        "passed": result.passed,
        "validate_rc": result.validate_rc,
        "validate_sh": result.validate_sh,
        "adapter": result.adapter,
        "error_text": result.error_text,
        "details": result.details,
        "stdout_tail": result.stdout_tail,
        "stderr_tail": result.stderr_tail,
    }


def extract_answer_files(record: dict[str, Any]) -> dict[str, str]:
    existing = record.get("answer_files_content")
    if isinstance(existing, dict) and existing:
        return {str(key): str(value) for key, value in existing.items()}
    qa = record.get("qa") if isinstance(record.get("qa"), dict) else {}
    nested = qa.get("answer_files") if isinstance(qa, dict) else None
    if isinstance(nested, dict) and nested:
        return {str(key): str(value) for key, value in nested.items()}
    answer = ""
    if isinstance(qa, dict):
        answer = str(qa.get("answer") or "")
    if not answer:
        answer = str(record.get("answer") or "")
    matches = FENCE_RE.findall(answer)
    names = [name.strip() for name, _body in matches]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(f"duplicate answer file blocks: {duplicates}")
    files = {
        name.strip(): body.replace("\r\n", "\n") for name, body in matches
    }
    if not files:
        files = {
            name.strip(): body.replace("\r\n", "\n")
            for name, body in BARE_INFO_RE.findall(answer)
        }
    allowed = record.get("answer_files") or (
        qa.get("required_answer_files") if isinstance(qa, dict) else None
    )
    if isinstance(allowed, list) and allowed and files:
        allowed_set = {str(item) for item in allowed}
        files = {name: body for name, body in files.items() if name in allowed_set}
    return files


class _Format(dict):
    def __missing__(self, key: str) -> str:
        raise ValueError(f"missing command/template field {key!r}")


def interpolate(value: Any, mapping: dict[str, str]) -> Any:
    if isinstance(value, str):
        return value.format_map(_Format(mapping))
    if isinstance(value, list):
        return [interpolate(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: interpolate(item, mapping) for key, item in value.items()}
    return value


class LocalWorkspace:
    def mkdir_p(self, path: str) -> None:
        Path(path).mkdir(parents=True, exist_ok=True)

    def rm_rf(self, path: str) -> None:
        target = Path(path)
        if target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
        elif target.exists():
            target.unlink()

    def write_text(self, path: str, content: str) -> None:
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content.replace("\r\n", "\n"), encoding="utf-8")

    def read_text(self, path: str) -> str | None:
        dest = Path(path)
        if not dest.is_file():
            return None
        return dest.read_text(encoding="utf-8")

    def upload_tree(self, local: Path, dest: str) -> None:
        target = Path(dest)
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(local, target)

    def copy_tree(self, src: str, dest: str) -> None:
        target = Path(dest)
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(src, target)

    def run(self, command: str, timeout: int = 180) -> tuple[int, str, str]:
        completed = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return completed.returncode, completed.stdout or "", completed.stderr or ""

    def close(self) -> None:
        return None


class RemoteWorkspace:
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        *,
        connect_timeout_seconds: int = 30,
    ) -> None:
        import paramiko

        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(
            host,
            port=port,
            username=user,
            password=password,
            timeout=connect_timeout_seconds,
            allow_agent=False,
            look_for_keys=False,
        )
        self.sftp = self.client.open_sftp()

    def close(self) -> None:
        self.sftp.close()
        self.client.close()

    def run(self, command: str, timeout: int = 180) -> tuple[int, str, str]:
        stdin, stdout, stderr = self.client.exec_command(command, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        code = stdout.channel.recv_exit_status()
        return code, out, err

    def mkdir_p(self, path: str) -> None:
        self.run(f"mkdir -p {json.dumps(path)}")

    def rm_rf(self, path: str) -> None:
        self.run(f"rm -rf {json.dumps(path)}")

    def write_text(self, path: str, content: str) -> None:
        parent = posixpath.dirname(path)
        self.mkdir_p(parent)
        with self.sftp.open(path, "w") as handle:
            handle.write(content.replace("\r\n", "\n"))

    def read_text(self, path: str) -> str | None:
        try:
            with self.sftp.open(path, "r") as handle:
                return handle.read().decode("utf-8", "replace")
        except OSError:
            return None

    def upload_tree(self, local: Path, dest: str) -> None:
        self.rm_rf(dest)
        for path in local.rglob("*"):
            if path.is_file():
                rel = path.relative_to(local).as_posix()
                self.write_text(posixpath.join(dest, rel), path.read_text(encoding="utf-8"))

    def copy_tree(self, src: str, dest: str) -> None:
        self.rm_rf(dest)
        code, _out, err = self.run(f"cp -a {json.dumps(src)} {json.dumps(dest)}")
        if code != 0:
            raise RuntimeError(f"copy_tree failed: {err[-1000:]}")


def _first_suffix_file(files: dict[str, str], suffixes: list[str]) -> str:
    for name in files:
        if any(name.endswith(suffix) for suffix in suffixes):
            return name
    raise ValueError(f"no file matching {suffixes} in {list(files)}")


def materialize_files_dir(
    workspace: Workspace,
    work: str,
    request: ValidationRequest,
    spec: dict[str, Any],
    _project_root: Path,
) -> str:
    dest = posixpath.join(work, str(spec.get("destination") or "input"))
    workspace.rm_rf(dest)
    for name, content in request.files.items():
        workspace.write_text(posixpath.join(dest, name), content)
    return dest


def materialize_overlay_tree(
    workspace: Workspace,
    work: str,
    request: ValidationRequest,
    spec: dict[str, Any],
    project_root: Path,
) -> str:
    fixture = spec.get("fixture")
    if not fixture:
        raise ValueError("overlay_tree materialize needs fixture")
    allowed = spec.get("allowed_files")
    if isinstance(allowed, list) and allowed:
        allowed_set = {str(item) for item in allowed}
        unknown = sorted(set(request.files) - allowed_set)
        if unknown:
            raise ValueError(f"overlay_tree forbids files: {unknown}")
    dest = posixpath.join(work, str(spec.get("destination") or "case"))
    local = Path(str(fixture))
    if not local.is_absolute():
        local = project_root / local
    if not local.is_dir():
        raise ValueError(f"overlay_tree fixture is missing: {local}")
    workspace.rm_rf(dest)
    workspace.upload_tree(local, dest)
    for name, content in request.files.items():
        workspace.write_text(posixpath.join(dest, name), content)
    return dest


def materialize_single_file(
    workspace: Workspace,
    work: str,
    request: ValidationRequest,
    spec: dict[str, Any],
    _project_root: Path,
) -> str:
    suffixes = [str(item) for item in (spec.get("suffixes") or [])]
    name = _first_suffix_file(request.files, suffixes)
    dest = posixpath.join(work, posixpath.basename(name))
    workspace.write_text(dest, request.files[name])
    return dest


def materialize_run_plan_dir(
    workspace: Workspace,
    work: str,
    request: ValidationRequest,
    spec: dict[str, Any],
    _project_root: Path,
) -> str:
    dest = posixpath.join(work, str(spec.get("destination") or "input"))
    workspace.rm_rf(dest)
    suffixes = [str(item) for item in (spec.get("source_suffixes") or [])]
    source = str(request.extra.get("source") or "")
    if not source and suffixes:
        source = _first_suffix_file(request.files, suffixes)
    if source and source not in request.files:
        raise ValueError(f"run_plan_dir missing source file {source!r}")
    mapping = {
        "sample_id": request.sample_id,
        "software": request.software,
        "source": source,
        **{str(key): str(value) for key, value in request.extra.items()},
    }
    plan = request.extra.get("run_plan")
    if plan is None:
        template = spec.get("plan_template")
        if template is None:
            raise ValueError("run_plan_dir needs extra.run_plan or plan_template")
        plan = interpolate(template, mapping)
    workspace.write_text(
        posixpath.join(dest, str(spec.get("plan_file") or "run.json")),
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n",
    )
    dataset_dir = str(spec.get("dataset_dir") or "dataset")
    for name, content in request.files.items():
        workspace.write_text(posixpath.join(dest, dataset_dir, name), content)
    return dest


MATERIALIZERS = {
    "files_dir": materialize_files_dir,
    "overlay_tree": materialize_overlay_tree,
    "single_file": materialize_single_file,
    "run_plan_dir": materialize_run_plan_dir,
}


class ShValidationAdapter:
    def __init__(
        self,
        *,
        policy: dict[str, Any],
        adapter_name: str,
        adapter: dict[str, Any],
        workspace: Workspace,
        project_root: Path = PROJECT_ROOT,
    ) -> None:
        self.policy = policy
        self.name = adapter_name
        self.adapter = adapter
        self.workspace = workspace
        self.project_root = project_root

    def close(self) -> None:
        self.workspace.close()

    def validate(self, request: ValidationRequest) -> ValidationResult:
        _canonical, spec = resolve_software(self.policy, request.software)
        validate_sh = resolve_validate_sh(self.policy, self.adapter, request.software)
        workload_root = str(self.adapter.get("workload_root") or "").rstrip("/")
        work_root = str(self.adapter.get("work_root") or "").rstrip("/")
        if not workload_root or not work_root:
            raise ValueError(
                f"adapter {self.name!r} needs workload_root and work_root"
            )
        work = posixpath.join(work_root, request.sample_id)
        output = posixpath.join(work, "out")
        self.workspace.rm_rf(work)
        self.workspace.mkdir_p(work)
        materialize = spec["materialize"]
        kind = str(materialize["type"])
        if kind not in MATERIALIZERS:
            known = ", ".join(sorted(MATERIALIZERS))
            raise ValueError(f"unsupported materialize.type {kind!r}; known: {known}")
        input_path = MATERIALIZERS[kind](
            self.workspace, work, request, materialize, self.project_root
        )
        project_manifest = build_project_manifest(
            request, input_path=input_path, work=work
        )
        self.workspace.write_text(
            posixpath.join(work, "project_manifest.json"),
            json.dumps(
                project_manifest,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        self.workspace.rm_rf(output)
        invoke = self.policy["invoke"]
        command = interpolate(
            str(invoke["command"]),
            {
                "workload_root": workload_root,
                "validate_sh": validate_sh,
                "input": input_path,
                "output": output,
            },
        )
        working = interpolate(
            str(invoke.get("working_directory") or "{workload_root}"),
            {"workload_root": workload_root, "validate_sh": validate_sh},
        )
        full_command = f"cd {json.dumps(working)} && {command}"
        timeout = int(spec.get("timeout_seconds") or 180)
        code, out, err = self.workspace.run(full_command, timeout=timeout)
        passed, details = self._judge(output, code)
        details["project_manifest"] = project_manifest
        error_text = ""
        if not passed:
            error_text = "\n".join(
                filter(None, [out[-2000:], err[-3000:], self._collect_error(output)])
            )
        return ValidationResult(
            passed=passed,
            validate_rc=code,
            validate_sh=validate_sh,
            adapter=self.name,
            error_text=error_text,
            details=details,
            stdout_tail=out[-1500:],
            stderr_tail=err[-1500:],
        )

    def _judge(self, output: str, validate_rc: int) -> tuple[bool, dict[str, Any]]:
        result_cfg = self.policy.get("result") or {}
        workload_name = str(result_cfg.get("workload_file") or "workload-result.json")
        result_name = str(result_cfg.get("result_file") or "result.json")
        workload_text = self.workspace.read_text(posixpath.join(output, workload_name))
        result_text = self.workspace.read_text(posixpath.join(output, result_name))
        workload = json.loads(workload_text) if workload_text else {}
        result = json.loads(result_text) if result_text else {}
        if workload:
            rule = result_cfg.get("workload_pass") or {}
            field = str(rule.get("field") or "outcome")
            expected = str(rule.get("value") or "PASS")
            passed = str(workload.get(field) or "") == expected
        elif result:
            rule = result_cfg.get("result_pass") or {}
            status_field = str(rule.get("status_field") or "status")
            status_value = str(rule.get("status_value") or "succeeded")
            exit_field = str(rule.get("exit_field") or "exit_code")
            passed = str(result.get(status_field) or "") == status_value and int(
                result.get(exit_field) or 1
            ) == 0
        else:
            passed = validate_rc == 0
        return passed, {
            "result": result,
            "workload": workload,
            "validate_rc": validate_rc,
        }

    def _collect_error(self, output: str) -> str:
        names = self.policy.get("result", {}).get("error_files") or [
            "result.json",
            "workload-result.json",
            "workload.log",
        ]
        chunks: list[str] = []
        for name in names:
            text = self.workspace.read_text(posixpath.join(output, str(name)))
            if text:
                chunks.append(f"===== {name} =====\n{text[:4000]}")
        blob = "\n".join(chunks) if chunks else "no validator artifacts"
        return blob[-8000:]


def build_workspace(adapter: dict[str, Any]) -> Workspace:
    kind = str(adapter.get("kind") or "")
    if kind == "local_sh":
        return LocalWorkspace()
    if kind == "remote_sh":
        password_env = str(adapter.get("password_env") or "CODE_VALIDATION_PASSWORD")
        password = os.environ.get(password_env, "")
        if not password:
            raise ValueError(
                f"remote_sh adapter needs {password_env} in the environment"
            )
        host = str(adapter.get("host") or "")
        user = str(adapter.get("user") or "")
        if not host or not user:
            raise ValueError("remote_sh adapter needs host and user")
        return RemoteWorkspace(
            host,
            int(adapter.get("port") or 22),
            user,
            password,
            connect_timeout_seconds=int(adapter.get("connect_timeout_seconds") or 30),
        )
    raise ValueError(f"unsupported adapter kind: {kind!r}")


def build_code_validation_adapter(
    policy: dict[str, Any] | Path,
    *,
    adapter_config: dict[str, Any] | Path | None = None,
    adapter_name: str | None = None,
    workspace: Workspace | None = None,
    project_root: Path = PROJECT_ROOT,
) -> ShValidationAdapter:
    if isinstance(policy, Path):
        policy = load_code_validation_config(policy)
    if adapter_config is None:
        relative = policy.get("adapter_config")
        if not relative:
            raise ValueError("adapter_config path or mapping is required")
        adapter_path = Path(str(relative))
        if not adapter_path.is_absolute():
            adapter_path = project_root / adapter_path
        adapter_config = load_adapter_config(adapter_path)
    elif isinstance(adapter_config, Path):
        adapter_config = load_adapter_config(adapter_config)
    selected = adapter_name or str(adapter_config.get("active_adapter") or "")
    adapters = adapter_config.get("adapters") or {}
    spec = adapters.get(selected)
    if not isinstance(spec, dict):
        known = ", ".join(sorted(adapters))
        raise ValueError(f"unknown adapter {selected!r}; known: {known}")
    return ShValidationAdapter(
        policy=policy,
        adapter_name=selected,
        adapter=spec,
        workspace=workspace or build_workspace(spec),
        project_root=project_root,
    )
