from __future__ import annotations
import argparse, json, os, re, urllib.request
from pathlib import Path

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def registration_payload(image_uri: str, digest: str, manifest: dict) -> dict:
    if not image_uri or "@" in image_uri or "://" in image_uri:
        raise ValueError("image URI must be a tag-free registry repository")
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError("digest must be sha256:<64 lowercase hex>")
    return {"imageUri": image_uri, "digest": digest, "manifest": manifest}


def validate_registration_response(response: dict, image_uri: str, digest: str, manifest: dict) -> dict:
    if response.get("imageUri") != image_uri:
        raise RuntimeError("registered image URI mismatch")
    if response.get("digest") != digest:
        raise RuntimeError("registered image digest mismatch")
    expected = [item["key"] for item in manifest["benchmarks"]]
    actual = [item.get("key") for item in response.get("benchmarks", [])]
    if actual != expected:
        raise RuntimeError(f"registered benchmark mismatch: {actual!r}")
    return {"registered": True, "imageId": response.get("id"), "imageUri": image_uri,
            "digest": digest, "benchmarkCount": len(actual)}

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Register an immutable EDA workload image")
    parser.add_argument("--manager-url", default=os.getenv("EVAL_MANAGER_URL"))
    parser.add_argument("--image-uri", default=os.getenv("EVAL_IMAGE_URI"))
    parser.add_argument("--digest", default=os.getenv("EVAL_IMAGE_DIGEST"))
    parser.add_argument("--token", default=os.getenv("EVAL_IMAGE_REGISTRATION_TOKEN"))
    parser.add_argument("--manifest", type=Path, default=Path("/opt/eval/image-manifest.json"))
    args = parser.parse_args(argv)
    if not all((args.manager_url, args.image_uri, args.digest, args.token)):
        parser.error("manager URL, image URI, digest, and token are required")
    manifest = json.loads(args.manifest.read_text())
    try:
        payload = registration_payload(args.image_uri, args.digest, manifest)
    except ValueError as error:
        parser.error(str(error))
    request = urllib.request.Request(
        f"{args.manager_url.rstrip('/')}/api/v1/images",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {args.token}", "Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=30) as response:
        registered = json.loads(response.read())
    print(json.dumps(validate_registration_response(registered, args.image_uri, args.digest, manifest)))

if __name__ == "__main__": main()
