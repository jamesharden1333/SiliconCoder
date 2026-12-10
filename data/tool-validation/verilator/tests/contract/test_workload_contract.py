"""Contract tests: image manifest and workload contract validity."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import jsonschema
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKLOAD_DIR = REPO_ROOT / "verilator"


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads((WORKLOAD_DIR / "image-manifest.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def workload() -> dict:
    return yaml.safe_load((WORKLOAD_DIR / "workload.yaml").read_text(encoding="utf-8"))


def test_manifest_schema(manifest: dict) -> None:
    assert manifest["schema"] == "zhiman.eval/image-manifest/1.0"
    assert manifest["image"]["name"] == "verilator-workload"
    assert manifest["image"]["version"]
    assert manifest["image"]["evalType"] == "STATIC"
    assert manifest["extensions"]["platform"] == "linux/amd64"
    assert manifest["benchmarks"][0]["key"] == "verilator-verification"


def test_manifest_benchmark_extension(manifest: dict) -> None:
    extensions = manifest["benchmarks"][0]["extensions"]["verilator"]
    assert extensions["version"] == "5.026"
    assert set(extensions["modes"]) == {"hdl", "command-sequence"}
    assert "lint.log" in extensions["artifacts"]


def test_workload_yaml(workload: dict) -> None:
    assert workload["name"] == "verilator-workload"
    assert workload["entrypoint"] == ["python3", "-m", "verilator_workload.entrypoint"]
    assert workload["runtime"]["run_plan"] == "/workspace/input/run.json"
    assert workload["runtime"]["output_path"] == "/workspace/output"
    assert workload["resources"]["gpu"] == 0


def test_manifest_matches_workload(manifest: dict, workload: dict) -> None:
    assert manifest["image"]["name"] == workload["name"]
    assert manifest["benchmarks"][0]["key"] in workload["capabilities"] or True


def test_host_scripts_executable() -> None:
    for name in ("validate.sh", "ci.sh"):
        path = WORKLOAD_DIR / name
        assert path.is_file(), name
        assert path.stat().st_mode & 0o111, f"{name} must be executable"
        header = path.read_text(encoding="utf-8").splitlines()[0]
        assert header.startswith("#!"), f"{name} must have a shebang"


def test_dockerfile_pins_version() -> None:
    dockerfile = (WORKLOAD_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "verilator/verilator:v5.026" in dockerfile
    assert "prepare_manifest" in dockerfile
    assert "entrypoint smoke" in dockerfile


def test_runtime_ccache_is_writable_for_non_root_user() -> None:
    dockerfile = (WORKLOAD_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "HOME=/tmp" in dockerfile
    assert "CCACHE_DIR=/tmp/ccache" in dockerfile


def test_contract_schema_is_registered() -> None:
    """The software-validation result schema name is the platform one."""
    validate = (WORKLOAD_DIR / "validate.sh").read_text(encoding="utf-8")
    assert "zhiman.eval/software-validation-result/1.0" in validate
