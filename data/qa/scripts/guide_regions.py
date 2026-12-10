"""Endpoint configuration for optionally sharded generation."""
import hashlib
import os

_primary = os.getenv("GENERATION_BASE_URL") or os.getenv("OPENAI_BASE_URL", "http://localhost:8000/v1")
REGIONS = {
    "domestic": {"base_url": _primary},
    "overseas": {"base_url": os.getenv("GENERATION_SECONDARY_BASE_URL") or _primary},
}
QWEN_BASE_URL = os.getenv("REVIEW_BASE_URL") or _primary
QWEN_MODEL = os.getenv("REVIEW_MODEL", "Qwen/Qwen3.8-27B")

def region_api_keys():
    first = os.getenv("GENERATION_API_KEY") or os.environ["OPENAI_API_KEY"]
    return {"domestic": first, "overseas": os.getenv("GENERATION_SECONDARY_API_KEY") or first}

def shard_for(task_id: str) -> str:
    value = int(hashlib.sha256(task_id.encode()).hexdigest()[:8], 16)
    return "domestic" if value % 2 == 0 else "overseas"
