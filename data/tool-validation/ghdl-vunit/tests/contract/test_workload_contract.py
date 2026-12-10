from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKLOAD_DIR = REPO_ROOT / "ghdl-vunit"


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads((WORKLOAD_DIR / "image-manifest.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def workload() -> dict:
    return yaml.safe_load((WORKLOAD_DIR / "workload.yaml").read_text(encoding="utf-8"))


def test_manifest_contract(manifest: dict) -> None:
    assert manifest["schema"] == "zhiman.eval/image-manifest/1.0"
    assert manifest["image"]["name"] == "ghdl-vunit-workload"
    assert manifest["image"]["version"] == "6.0.0-4.7.0"
    assert manifest["image"]["evalType"] == "STATIC"
    assert manifest["benchmarks"][0]["key"] == "ghdl-compile"
    extension = manifest["benchmarks"][0]["extensions"]["ghdlVunit"]
    assert extension["validationLevel"] == "compile_execution"
    assert extension["semanticValidation"] == "optional_submitted_tests"
    assert manifest["extensions"]["platform"] == "linux/amd64"


def test_versions_sources_and_licenses_are_pinned(manifest: dict) -> None:
    sources = manifest["extensions"]["sources"]
    assert sources["ghdl"]["tag"] == "v6.0.0"
    assert len(sources["ghdl"]["commit"]) == 40
    assert sources["ghdl"]["license"] == "GPL-2.0-only"
    assert sources["vunit"]["tag"] == "v4.7.0"
    assert len(sources["vunit"]["commit"]) == 40
    assert len(sources["vunit"]["packageSha256"]) == 64
    assert sources["vunit"]["license"] == "MPL-2.0"


def test_workload_contract(workload: dict) -> None:
    assert workload["name"] == "ghdl-vunit-workload"
    assert workload["entrypoint"] == ["python3", "-m", "ghdl_vunit_workload.entrypoint"]
    assert workload["runtime"]["run_plan"] == "/workspace/input/run.json"
    assert workload["runtime"]["output_path"] == "/workspace/output"
    assert workload["resources"] == {"cpu": "2", "memory": "1Gi", "gpu": 0}


def test_host_scripts_are_executable() -> None:
    for name in ("validate.sh", "ci.sh"):
        path = WORKLOAD_DIR / name
        assert path.is_file()
        assert path.stat().st_mode & 0o111
        assert path.read_text(encoding="utf-8").startswith("#!")


def test_dockerfile_pins_base_and_package_hash() -> None:
    dockerfile = (WORKLOAD_DIR / "Dockerfile").read_text(encoding="utf-8")
    requirements = (WORKLOAD_DIR / "requirements-vunit.txt").read_text(encoding="utf-8")
    assert "6.0.0-gcc-ubuntu-22.04@sha256:" in dockerfile
    assert "--require-hashes" in dockerfile
    assert "--no-build-isolation" in dockerfile
    assert "vunit_hdl==4.7.0 --hash=sha256:" in requirements
    assert "entrypoint smoke" in dockerfile


def test_validate_sh_uses_common_result_schema_and_isolation() -> None:
    validate = (WORKLOAD_DIR / "validate.sh").read_text(encoding="utf-8")
    assert "zhiman.eval/software-validation-result/1.0" in validate
    for option in (
        "docker run --rm",
        "--platform linux/amd64",
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit 128",
        "--memory 1g",
        "--cpus 2",
    ):
        assert option in validate
