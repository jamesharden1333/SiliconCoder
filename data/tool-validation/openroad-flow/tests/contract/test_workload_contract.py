from __future__ import annotations

import json
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator


def test_image_manifest_matches_repository_schema() -> None:
    workload = Path(__file__).resolve().parents[2]
    repository = workload.parent
    manifest = json.loads((workload / "image-manifest.json").read_text(encoding="utf-8"))
    schema = json.loads(
        (repository / "contracts/image-manifest/image-manifest.schema.json").read_text(encoding="utf-8")
    )
    Draft202012Validator(schema).validate(manifest)
    assert manifest["image"]["name"] == "openroad-flow-workload"
    assert manifest["image"]["evalType"] == "STATIC"
    assert [item["key"] for item in manifest["benchmarks"]] == ["openroad-rtl-to-gds"]


def test_workload_declares_standard_paths_and_resource_profile() -> None:
    workload = Path(__file__).resolve().parents[2]
    definition = yaml.safe_load((workload / "workload.yaml").read_text(encoding="utf-8"))
    assert definition["api_version"] == "zhiman.eval.workload/v1"
    assert definition["assets"]["image_manifest"] == "/opt/eval/image-manifest.json"
    assert definition["runtime"]["run_plan"] == "/workspace/input/run.json"
    assert definition["runtime"]["output_path"] == "/workspace/output"
    assert definition["resources"] == {"cpu": "4", "memory": "8Gi", "gpu": 0}
