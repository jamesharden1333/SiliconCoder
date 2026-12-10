from __future__ import annotations

import pytest

from yosys_workload import entrypoint
from yosys_workload.register import registration_payload, validate_registration_response


def test_registration_payload_keeps_uri_and_digest_separate() -> None:
    digest = "sha256:" + "a" * 64
    payload = registration_payload("harbor.example/evaluation/yosys-workload", digest, {"schema": "x"})
    assert payload == {
        "imageUri": "harbor.example/evaluation/yosys-workload",
        "digest": digest,
        "manifest": {"schema": "x"},
    }


@pytest.mark.parametrize("digest", ["latest", "sha256:ABC", "sha256:" + "a" * 63])
def test_registration_rejects_nonimmutable_digest(digest: str) -> None:
    with pytest.raises(ValueError, match="digest"):
        registration_payload("harbor.example/evaluation/yosys-workload", digest, {})


def test_registration_response_must_match_published_artifact() -> None:
    uri = "harbor.example/evaluation/yosys-workload"
    digest = "sha256:" + "a" * 64
    manifest = {"benchmarks": [{"key": "yosys-synthesis"}]}
    response = {
        "id": "img-yosys",
        "imageUri": uri,
        "digest": digest,
        "benchmarks": [{"key": "yosys-synthesis"}],
    }
    assert validate_registration_response(response, uri, digest, manifest)["imageId"] == "img-yosys"

    with pytest.raises(RuntimeError, match="digest mismatch"):
        validate_registration_response({**response, "digest": "sha256:" + "b" * 64}, uri, digest, manifest)


def test_entrypoint_dispatches_register_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[str] | None = None

    def fake_register(argv: list[str] | None = None) -> None:
        nonlocal received
        received = argv

    monkeypatch.setattr(entrypoint.register, "main", fake_register)
    monkeypatch.setattr("sys.argv", ["yosys-workload", "register", "--manager-url", "https://manager"])

    assert entrypoint.main() == 0
    assert received == ["--manager-url", "https://manager"]
