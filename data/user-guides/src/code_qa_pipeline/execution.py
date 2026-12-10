from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .contracts import validate_contract
from .models import Issue, QASample, VerificationResult
from .utils import safe_name


class ExecutionVerifier(Protocol):
    def verify(self, sample: QASample) -> VerificationResult: ...


class ExecutionFailure(RuntimeError):
    def __init__(
        self,
        failure_class: str,
        code: str,
        message: str,
        *,
        repair_target: list[str],
        retryable: bool,
        evidence: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.failure_class = failure_class
        self.code = code
        self.repair_target = repair_target
        self.retryable = retryable
        self.evidence = evidence or []


def _bounded(value: str, limit: int = 65536) -> str:
    if len(value) <= limit:
        return value
    half = limit // 2
    return (
        f"{value[:half]}\n... <truncated {len(value) - limit} characters> ...\n"
        f"{value[-half:]}"
    )


def _command_result(
    spec: dict[str, Any],
    completed: subprocess.CompletedProcess[str] | None,
    *,
    duration_seconds: float,
    error: str | None = None,
) -> dict[str, Any]:
    return {
        "name": spec["name"],
        "kind": spec["kind"],
        "command": spec["command"],
        "exit_code": completed.returncode if completed is not None else None,
        "stdout": _bounded(completed.stdout) if completed is not None else "",
        "stderr": _bounded(completed.stderr) if completed is not None else "",
        "duration_seconds": round(duration_seconds, 3),
        "error": error,
    }


def _safe_relative_path(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ExecutionFailure(
            "policy_violation",
            "unsafe_answer_path",
            f"Unsafe answer file path: {value!r}",
            repair_target=["answer"],
            retryable=False,
        )
    return path


def _normalized_commands(config: dict[str, Any]) -> list[dict[str, Any]]:
    raw = config.get("commands", [])
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ExecutionFailure(
            "policy_violation",
            "missing_validation_commands",
            "validation.commands must contain at least one trusted command",
            repair_target=["environment"],
            retryable=False,
        )
    default_timeout = int(config.get("timeout_seconds", 300))
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if isinstance(item, str):
            command = item.strip()
            spec = {
                "name": f"command-{index + 1}",
                "kind": "test",
                "command": command,
                "timeout_seconds": default_timeout,
            }
        elif isinstance(item, dict):
            command = str(item.get("command", "")).strip()
            kind = str(item.get("kind", "test")).strip()
            if kind not in {"compile", "test", "run", "lint"}:
                raise ExecutionFailure(
                    "policy_violation",
                    "invalid_command_kind",
                    f"Validation command {index + 1} has unsupported kind {kind!r}",
                    repair_target=["environment"],
                    retryable=False,
                )
            spec = {
                "name": str(item.get("name") or f"command-{index + 1}"),
                "kind": kind,
                "command": command,
                "timeout_seconds": int(item.get("timeout_seconds", default_timeout)),
            }
        else:
            command = ""
            spec = {}
        if not command:
            raise ExecutionFailure(
                "policy_violation",
                "invalid_validation_command",
                f"Validation command {index + 1} is empty or invalid",
                repair_target=["environment"],
                retryable=False,
            )
        if spec["timeout_seconds"] < 1:
            raise ExecutionFailure(
                "policy_violation",
                "invalid_command_timeout",
                f"Validation command {index + 1} timeout must be positive",
                repair_target=["environment"],
                retryable=False,
            )
        result.append(spec)
    return result


def _validated(result: VerificationResult) -> VerificationResult:
    validate_contract("verification_result", result.to_dict())
    return result


def _failure_result(
    failure: ExecutionFailure,
    *,
    mode: str,
    command_records: list[dict[str, Any]] | None = None,
    extra_details: dict[str, Any] | None = None,
) -> VerificationResult:
    details = {"mode": mode, "commands": command_records or []}
    if extra_details:
        details.update(extra_details)
    return _validated(
        VerificationResult(
            stage="execution_verify",
            passed=False,
            summary=str(failure),
            failure_class=failure.failure_class,
            issues=[
                Issue(
                    code=failure.code,
                    message=str(failure),
                    severity="error",
                    evidence=failure.evidence,
                    repair_target=failure.repair_target,
                    retryable=failure.retryable,
                )
            ],
            details=details,
            cached=False,
        )
    )


@dataclass(slots=True)
class MockExecutionVerifier:
    passed: bool = True
    summary: str = "Mock execution verification passed."

    def verify(self, sample: QASample) -> VerificationResult:
        del sample
        if self.passed:
            return _validated(
                VerificationResult(
                    stage="execution_verify",
                    passed=True,
                    summary=self.summary,
                    failure_class=None,
                    issues=[],
                    details={"mode": "mock", "commands": []},
                )
            )
        return _failure_result(
            ExecutionFailure(
                "test_failure",
                "mock_execution_failure",
                self.summary,
                repair_target=["answer"],
                retryable=True,
            ),
            mode="mock",
        )


@dataclass(slots=True)
class RepositoryExecutionVerifier:
    config: dict[str, Any]

    @staticmethod
    def _run(
        argv: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = 120,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )

    def _docker_binary(self) -> str:
        value = str(self.config.get("docker_binary", "docker"))
        if os.path.sep in value:
            if not Path(value).is_file():
                raise ExecutionFailure(
                    "docker_unavailable",
                    "docker_binary_missing",
                    f"Docker binary does not exist: {value}",
                    repair_target=["environment"],
                    retryable=True,
                )
            return value
        resolved = shutil.which(value)
        if not resolved:
            raise ExecutionFailure(
                "docker_unavailable",
                "docker_binary_missing",
                f"Docker binary {value!r} is not on PATH",
                repair_target=["environment"],
                retryable=True,
            )
        return resolved

    def _docker_preflight(self) -> dict[str, str]:
        image = str(self.config.get("image", "")).strip()
        if not image:
            raise ExecutionFailure(
                "policy_violation",
                "missing_validation_image",
                "validation.image is required in docker mode",
                repair_target=["environment"],
                retryable=False,
            )
        binary = self._docker_binary()
        try:
            version = self._run(
                [binary, "version", "--format", "{{.Server.Version}}"],
                timeout=int(self.config.get("preflight_timeout_seconds", 30)),
            )
        except subprocess.TimeoutExpired as exc:
            raise ExecutionFailure(
                "timeout_infra",
                "docker_preflight_timeout",
                "Docker daemon preflight timed out",
                repair_target=["environment"],
                retryable=True,
                evidence=[str(exc)],
            ) from exc
        if version.returncode != 0 or not version.stdout.strip():
            raise ExecutionFailure(
                "docker_unavailable",
                "docker_daemon_unavailable",
                "Docker daemon is unavailable to the current user",
                repair_target=["environment"],
                retryable=True,
                evidence=[_bounded(version.stderr or version.stdout, 4000)],
            )

        inspect = self._run(
            [binary, "image", "inspect", "--format", "{{.Id}}", image],
            timeout=int(self.config.get("preflight_timeout_seconds", 30)),
        )
        if inspect.returncode != 0 and bool(self.config.get("pull_if_missing", False)):
            try:
                pull = self._run(
                    [binary, "pull", image],
                    timeout=int(self.config.get("pull_timeout_seconds", 1800)),
                )
            except subprocess.TimeoutExpired as exc:
                raise ExecutionFailure(
                    "timeout_infra",
                    "docker_pull_timeout",
                    f"Timed out while pulling validation image {image}",
                    repair_target=["environment"],
                    retryable=True,
                    evidence=[str(exc)],
                ) from exc
            if pull.returncode == 0:
                inspect = self._run(
                    [binary, "image", "inspect", "--format", "{{.Id}}", image],
                    timeout=int(self.config.get("preflight_timeout_seconds", 30)),
                )
        if inspect.returncode != 0 or not inspect.stdout.strip():
            raise ExecutionFailure(
                "image_missing",
                "validation_image_missing",
                f"Validation image is not locally available: {image}",
                repair_target=["environment"],
                retryable=True,
                evidence=[_bounded(inspect.stderr or inspect.stdout, 4000)],
            )
        return {
            "docker_binary": binary,
            "docker_server_version": version.stdout.strip(),
            "image": image,
            "image_id": inspect.stdout.strip(),
        }

    def preflight(self, *, check_repository: bool = False) -> dict[str, Any]:
        mode = str(self.config.get("mode", "docker"))
        commands = _normalized_commands(self.config)
        if mode == "docker":
            if str(self.config.get("network", "none")) != "none":
                raise ExecutionFailure(
                    "policy_violation",
                    "docker_network_must_be_disabled",
                    "Docker validation requires network=none",
                    repair_target=["environment"],
                    retryable=False,
                )
            result: dict[str, Any] = self._docker_preflight()
        elif mode == "local":
            if not bool(self.config.get("allow_host_execution", False)):
                raise ExecutionFailure(
                    "policy_violation",
                    "host_execution_not_allowed",
                    "Local execution requires allow_host_execution=true",
                    repair_target=["environment"],
                    retryable=False,
                )
            result = {"mode": "local"}
        else:
            raise ExecutionFailure(
                "policy_violation",
                "unsupported_execution_mode",
                f"Unsupported execution mode: {mode}",
                repair_target=["environment"],
                retryable=False,
            )
        result["commands"] = commands
        if check_repository:
            repo_path = self._repo_path()
            resolved_commit = self._resolve_base_commit(repo_path)
            result["repo_path"] = str(repo_path)
            result["resolved_base_commit"] = resolved_commit
        return result

    def _repo_path(self) -> Path:
        value = self.config.get("repo_path")
        if not value:
            raise ExecutionFailure(
                "checkout_failure",
                "repo_path_missing",
                "validation.repo_path is required for execution",
                repair_target=["environment"],
                retryable=True,
            )
        path = Path(str(value)).expanduser().resolve()
        if not path.is_dir():
            raise ExecutionFailure(
                "checkout_failure",
                "repo_path_missing",
                f"Repository path does not exist: {path}",
                repair_target=["environment"],
                retryable=True,
            )
        return path

    def _resolve_base_commit(self, repo_path: Path) -> str:
        base_commit = str(self.config.get("base_commit") or "").strip()
        if not base_commit:
            raise ExecutionFailure(
                "checkout_failure",
                "base_commit_missing",
                "validation.base_commit is required; HEAD is not an auditable snapshot",
                repair_target=["environment"],
                retryable=False,
            )
        verify = self._run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", f"{base_commit}^{{commit}}"],
            timeout=int(self.config.get("setup_timeout_seconds", 120)),
        )
        if verify.returncode != 0:
            raise ExecutionFailure(
                "checkout_failure",
                "base_commit_unavailable",
                f"Base commit is unavailable: {base_commit}",
                repair_target=["environment"],
                retryable=True,
                evidence=[_bounded(verify.stderr, 4000)],
            )
        return verify.stdout.strip()

    def _materialize_git_worktree(self, root: Path) -> tuple[Path, str]:
        repo_path = self._repo_path()
        resolved_commit = self._resolve_base_commit(repo_path)
        target = root / "worktree"
        completed = self._run(
            [
                "git",
                "-C",
                str(repo_path),
                "worktree",
                "add",
                "--detach",
                str(target),
                resolved_commit,
            ],
            timeout=int(self.config.get("setup_timeout_seconds", 120)),
        )
        if completed.returncode != 0:
            raise ExecutionFailure(
                "checkout_failure",
                "worktree_create_failed",
                "Could not create an ephemeral Git worktree",
                repair_target=["environment"],
                retryable=True,
                evidence=[_bounded(completed.stderr, 4000)],
            )
        return target, resolved_commit

    def _apply_patch(
        self,
        worktree: Path,
        patch_path: Path,
        *,
        label: str,
        answer_controlled: bool,
    ) -> None:
        if not patch_path.is_file():
            raise ExecutionFailure(
                "policy_violation",
                f"{label}_patch_missing",
                f"{label} patch does not exist: {patch_path}",
                repair_target=["environment"],
                retryable=False,
            )
        command = [
            "git",
            "-C",
            str(worktree),
            "apply",
            "--whitespace=nowarn",
            str(patch_path),
        ]
        check = self._run(command[:4] + ["--check", *command[4:]])
        if check.returncode != 0:
            raise ExecutionFailure(
                "answer_semantic" if answer_controlled else "policy_violation",
                f"{label}_patch_not_applicable",
                f"Could not apply {label} patch",
                repair_target=["answer"] if answer_controlled else ["environment"],
                retryable=answer_controlled,
                evidence=[_bounded(check.stderr, 6000)],
            )
        completed = self._run(command)
        if completed.returncode != 0:
            raise ExecutionFailure(
                "answer_semantic" if answer_controlled else "policy_violation",
                f"{label}_patch_apply_failed",
                f"Applying {label} patch failed after a successful check",
                repair_target=["answer"] if answer_controlled else ["environment"],
                retryable=answer_controlled,
                evidence=[_bounded(completed.stderr, 6000)],
            )

    def _safe_file_target(self, worktree: Path, raw_path: str) -> Path:
        relative = _safe_relative_path(raw_path)
        target = worktree / relative
        current = worktree
        for part in relative.parts[:-1]:
            current = current / part
            if current.exists() and current.is_symlink():
                raise ExecutionFailure(
                    "policy_violation",
                    "answer_path_uses_symlink",
                    f"Answer path traverses a symlink: {raw_path!r}",
                    repair_target=["answer"],
                    retryable=False,
                )
        if target.exists() and target.is_symlink():
            raise ExecutionFailure(
                "policy_violation",
                "answer_target_is_symlink",
                f"Answer target is a symlink: {raw_path!r}",
                repair_target=["answer"],
                retryable=False,
            )
        resolved_parent = target.parent.resolve()
        if not resolved_parent.is_relative_to(worktree.resolve()):
            raise ExecutionFailure(
                "policy_violation",
                "answer_path_escapes_worktree",
                f"Answer path escapes the worktree: {raw_path!r}",
                repair_target=["answer"],
                retryable=False,
            )
        return target

    def _apply_answer(self, sample: QASample, worktree: Path, root: Path) -> None:
        answer_type = sample.answer.get("type")
        if answer_type == "patch":
            patch_text = sample.answer.get("patch")
            if not isinstance(patch_text, str) or not patch_text.strip():
                raise ExecutionFailure(
                    "answer_semantic",
                    "answer_patch_empty",
                    "Patch answer has no non-empty patch",
                    repair_target=["answer"],
                    retryable=True,
                )
            patch_path = root / "answer.patch"
            patch_path.write_text(patch_text, encoding="utf-8")
            self._apply_patch(
                worktree,
                patch_path,
                label="answer",
                answer_controlled=True,
            )
            return
        if answer_type == "files":
            files = sample.answer.get("files")
            if not isinstance(files, list) or not files:
                raise ExecutionFailure(
                    "answer_semantic",
                    "answer_files_empty",
                    "Files answer must contain a non-empty list",
                    repair_target=["answer"],
                    retryable=True,
                )
            for item in files:
                if not isinstance(item, dict) or "path" not in item or "content" not in item:
                    raise ExecutionFailure(
                        "answer_semantic",
                        "answer_file_invalid",
                        "Each answer file must contain path and content",
                        repair_target=["answer"],
                        retryable=True,
                    )
                target = self._safe_file_target(worktree, str(item["path"]))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(str(item["content"]), encoding="utf-8")
            return
        raise ExecutionFailure(
            "policy_violation",
            "answer_not_materializable",
            "Execution requires answer.type=patch or answer.type=files",
            repair_target=["answer"],
            retryable=False,
        )

    def _resolve_test_patch(self) -> Path | None:
        raw = self.config.get("test_patch_path")
        if not raw:
            return None
        path = Path(str(raw))
        if path.is_absolute() and path.is_file():
            return path.resolve()
        for root_key in ("patch_root", "input_dir"):
            root_value = self.config.get(root_key)
            if root_value:
                candidate = Path(str(root_value)).expanduser().resolve() / path
                if candidate.is_file():
                    return candidate.resolve()
        raise ExecutionFailure(
            "policy_violation",
            "held_out_test_missing",
            f"Held-out test patch is unavailable: {raw}",
            repair_target=["environment"],
            retryable=False,
        )

    def _local_env(self, root: Path) -> dict[str, str]:
        home = root / "home"
        temp = root / "tmp"
        home.mkdir(exist_ok=True)
        temp.mkdir(exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": str(home),
            "TMPDIR": str(temp),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "CI": "1",
        }
        configured = self.config.get("environment", {})
        if isinstance(configured, dict):
            env.update({str(key): str(value) for key, value in configured.items()})
        return env

    def _docker_command(
        self,
        spec: dict[str, Any],
        worktree: Path,
        preflight: dict[str, Any],
        container_name: str,
    ) -> list[str]:
        argv = [
            preflight["docker_binary"],
            "run",
            "--rm",
            "--name",
            container_name,
            "--network",
            str(self.config.get("network", "none")),
            "--pids-limit",
            str(int(self.config.get("pids_limit", 512))),
            "--memory",
            str(self.config.get("memory", "4g")),
            "--cpus",
            str(self.config.get("cpus", "2")),
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--env",
            "HOME=/tmp/home",
            "--env",
            "TMPDIR=/tmp",
            "--env",
            "XDG_CACHE_HOME=/tmp/cache",
            "--env",
            "CI=1",
        ]
        if bool(self.config.get("read_only_rootfs", True)):
            argv.append("--read-only")
            argv.extend(["--tmpfs", "/tmp:rw,nosuid,nodev,size=1g"])
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            argv.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
        argv.extend(["-v", f"{worktree}:/workspace:rw", "-w", "/workspace"])
        configured = self.config.get("environment", {})
        if isinstance(configured, dict):
            for key, value in configured.items():
                argv.extend(["--env", f"{key}={value}"])
        argv.extend(
            [
                preflight["image"],
                str(self.config.get("shell", "/bin/sh")),
                "-lc",
                spec["command"],
            ]
        )
        return argv

    def _remove_container(self, binary: str, name: str) -> None:
        self._run([binary, "rm", "-f", name], timeout=30)

    def verify(self, sample: QASample) -> VerificationResult:
        mode = str(self.config.get("mode", "docker"))
        command_records: list[dict[str, Any]] = []
        root = Path(tempfile.mkdtemp(prefix=f"code-qa-{safe_name(sample.id)}-"))
        worktree: Path | None = None
        repo_path: Path | None = None
        preflight: dict[str, Any] = {}
        resolved_commit: str | None = None
        held_out_test_applied = False
        try:
            preflight = self.preflight()
            repo_path = self._repo_path()
            worktree, resolved_commit = self._materialize_git_worktree(root)
            self._apply_answer(sample, worktree, root)
            test_patch = self._resolve_test_patch()
            if test_patch is not None:
                self._apply_patch(
                    worktree,
                    test_patch,
                    label="held_out_test",
                    answer_controlled=False,
                )
                held_out_test_applied = True

            local_env = self._local_env(root) if mode == "local" else None
            for index, spec in enumerate(preflight["commands"]):
                started = time.monotonic()
                container_name = (
                    f"code-qa-{safe_name(sample.id)[:35]}-{os.getpid()}-{index}"
                )
                try:
                    if mode == "local":
                        argv = ["/bin/sh", "-lc", spec["command"]]
                        cwd = worktree
                    else:
                        argv = self._docker_command(
                            spec,
                            worktree,
                            preflight,
                            container_name,
                        )
                        cwd = None
                    completed = self._run(
                        argv,
                        cwd=cwd,
                        timeout=spec["timeout_seconds"],
                        env=local_env,
                    )
                except subprocess.TimeoutExpired as exc:
                    if mode == "docker":
                        self._remove_container(preflight["docker_binary"], container_name)
                    duration = time.monotonic() - started
                    command_records.append(
                        _command_result(
                            spec,
                            None,
                            duration_seconds=duration,
                            error=f"timeout after {spec['timeout_seconds']}s",
                        )
                    )
                    raise ExecutionFailure(
                        "compile_failure" if spec["kind"] == "compile" else "test_failure",
                        "validation_command_timeout",
                        f"Validation command {spec['name']!r} timed out",
                        repair_target=["answer"],
                        retryable=True,
                        evidence=[spec["command"], _bounded(str(exc), 2000)],
                    ) from exc

                duration = time.monotonic() - started
                receipt = _command_result(spec, completed, duration_seconds=duration)
                command_records.append(receipt)
                if completed.returncode != 0:
                    raise ExecutionFailure(
                        "compile_failure" if spec["kind"] == "compile" else "test_failure",
                        "validation_command_failed",
                        (
                            f"Validation command {spec['name']!r} failed with exit code "
                            f"{completed.returncode}"
                        ),
                        repair_target=["answer"],
                        retryable=True,
                        evidence=[
                            spec["command"],
                            _bounded(completed.stderr or completed.stdout, 8000),
                        ],
                    )

            details = {
                "mode": mode,
                "commands": command_records,
                "resolved_base_commit": resolved_commit,
                "held_out_test_applied": held_out_test_applied,
            }
            for key in ("docker_server_version", "image", "image_id"):
                if key in preflight:
                    details[key] = preflight[key]
            return _validated(
                VerificationResult(
                    stage="execution_verify",
                    passed=True,
                    summary=f"All {len(command_records)} validation command(s) passed.",
                    failure_class=None,
                    issues=[],
                    details=details,
                    cached=False,
                )
            )
        except ExecutionFailure as failure:
            return _failure_result(
                failure,
                mode=mode,
                command_records=command_records,
                extra_details={
                    "resolved_base_commit": resolved_commit,
                    "held_out_test_applied": held_out_test_applied,
                    **{
                        key: preflight[key]
                        for key in ("docker_server_version", "image", "image_id")
                        if key in preflight
                    },
                },
            )
        except Exception as exc:
            return _failure_result(
                ExecutionFailure(
                    "unknown",
                    "unexpected_execution_error",
                    f"Unexpected execution verifier error: {type(exc).__name__}: {exc}",
                    repair_target=["environment"],
                    retryable=False,
                ),
                mode=mode,
                command_records=command_records,
            )
        finally:
            if worktree is not None and repo_path is not None:
                self._run(
                    [
                        "git",
                        "-C",
                        str(repo_path),
                        "worktree",
                        "remove",
                        "--force",
                        str(worktree),
                    ],
                    timeout=60,
                )
            shutil.rmtree(root, ignore_errors=True)


def create_execution_verifier(config: dict[str, Any]) -> ExecutionVerifier:
    mode = str(config.get("mode", "docker"))
    if mode == "mock":
        return MockExecutionVerifier(
            passed=bool(config.get("mock_passed", True)),
            summary=str(config.get("mock_summary", "Mock execution verification passed.")),
        )
    return RepositoryExecutionVerifier(config)
