from __future__ import annotations
import argparse, json, os, re, urllib.request
from pathlib import Path
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
def payload(uri: str, digest: str, manifest: dict) -> dict:
    if not uri or "@" in uri or "://" in uri: raise ValueError("image URI must be a tag-free repository")
    if not DIGEST_RE.fullmatch(digest): raise ValueError("invalid digest")
    return {"imageUri":uri,"digest":digest,"manifest":manifest}
def main(argv=None):
    p=argparse.ArgumentParser(); p.add_argument("--manager-url",default=os.getenv("EVAL_MANAGER_URL")); p.add_argument("--image-uri",default=os.getenv("EVAL_IMAGE_URI")); p.add_argument("--digest",default=os.getenv("EVAL_IMAGE_DIGEST")); p.add_argument("--token",default=os.getenv("EVAL_IMAGE_REGISTRATION_TOKEN")); p.add_argument("--manifest",type=Path,default=Path("/opt/eval/image-manifest.json")); a=p.parse_args(argv)
    if not all((a.manager_url,a.image_uri,a.digest,a.token)): p.error("manager URL, image URI, digest, and token are required")
    body=payload(a.image_uri,a.digest,json.loads(a.manifest.read_text()))
    req=urllib.request.Request(f"{a.manager_url.rstrip('/')}/api/v1/images",data=json.dumps(body).encode(),headers={"Authorization":f"Bearer {a.token}","Content-Type":"application/json"},method="POST")
    with urllib.request.urlopen(req,timeout=30) as response: print(response.read().decode())
