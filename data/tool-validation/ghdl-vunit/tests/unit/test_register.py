from __future__ import annotations

import pytest

from ghdl_vunit_workload.register import registration_payload, validate_registration_response

DIGEST = "sha256:" + "a" * 64
MANIFEST = {"benchmarks": [{"key": "ghdl-vunit-tests"}]}


def test_registration_payload_uses_immutable_digest() -> None:
    assert registration_payload("harbor.example/evaluation/ghdl-vunit-workload", DIGEST, MANIFEST) == {
        "imageUri": "harbor.example/evaluation/ghdl-vunit-workload",
        "digest": DIGEST,
        "manifest": MANIFEST,
    }


@pytest.mark.parametrize("digest", ["latest", "sha256:abc", "sha256:" + "A" * 64])
def test_registration_payload_rejects_bad_digest(digest: str) -> None:
    with pytest.raises(ValueError, match="digest"):
        registration_payload("harbor.example/evaluation/ghdl-vunit-workload", digest, MANIFEST)


def test_registration_response_must_preserve_identity() -> None:
    response = {
        "id": "image-1",
        "imageUri": "harbor.example/evaluation/ghdl-vunit-workload",
        "digest": DIGEST,
        "benchmarks": [{"key": "ghdl-vunit-tests"}],
    }
    result = validate_registration_response(
        response, "harbor.example/evaluation/ghdl-vunit-workload", DIGEST, MANIFEST
    )
    assert result["registered"] is True
    assert result["benchmarkCount"] == 1
