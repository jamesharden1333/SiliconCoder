from __future__ import annotations

import argparse
import json
import os
import re
import urllib.request
from pathlib import Path

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def registration_payload(image_uri: str, digest: str, manifest: dict) -> dict:
    if not image_uri or "@" in image_uri or "://" in image_uri:
        raise ValueError("image URI must be a tag-free registry repository")
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError("digest must be sha256:<64 lowercase hex>")
    return {"imageUri": image_uri, "digest": digest, "manifest": manifest}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manager-url", default=os.getenv("EVAL_MANAGER_URL"))
    parser.add_argument("--image-uri", default=os.getenv("EVAL_IMAGE_URI"))
    parser.add_argument("--digest", default=os.getenv("EVAL_IMAGE_DIGEST"))
    parser.add_argument("--token", default=os.getenv("EVAL_IMAGE_REGISTRATION_TOKEN"))
    parser.add_argument("--manifest", type=Path, default=Path("/opt/eval/image-manifest.json"))
    args = parser.parse_args(argv)
    if not all((args.manager_url, args.image_uri, args.digest, args.token)):
        parser.error("manager URL, image URI, digest, and token are required")
    manifest = json.loads(args.manifest.read_text())
    request = urllib.request.Request(
        args.manager_url.rstrip("/") + "/api/v1/images",
        data=json.dumps(registration_payload(args.image_uri, args.digest, manifest)).encode(),
        method="POST",
        headers={"Authorization": "Bearer " + args.token, "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        print(response.read().decode())
    return 0
