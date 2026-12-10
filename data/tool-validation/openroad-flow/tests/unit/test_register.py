from __future__ import annotations

import pytest

from openroad_flow_workload.register import registration_payload, validate_registration_response


def manifest() -> dict:
    return {"benchmarks": [{"key": "openroad-rtl-to-gds"}]}


def test_registration_uses_immutable_digest() -> None:
    digest = "sha256:" + "a" * 64
    payload = registration_payload("harbor.example/evaluation/openroad-flow-workload", digest, manifest())
    assert payload["digest"] == digest


def test_registration_rejects_tagged_uri() -> None:
    with pytest.raises(ValueError, match="tag-free"):
        registration_payload("harbor.example/openroad:26Q2", "sha256:" + "a" * 64, manifest())


def test_registration_response_checks_benchmark() -> None:
    digest = "sha256:" + "b" * 64
    response = {
        "id": "image-1",
        "imageUri": "harbor.example/evaluation/openroad-flow-workload",
        "digest": digest,
        "benchmarks": [{"key": "openroad-rtl-to-gds"}],
    }
    result = validate_registration_response(response, response["imageUri"], digest, manifest())
    assert result["benchmarkCount"] == 1
