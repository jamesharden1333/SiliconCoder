"""Per-attempt accounting; missing usage is unknown, never zero."""
import json, os, time, uuid
from pathlib import Path

def save(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2)); os.replace(tmp, path)

def start(root, model, provider, stage, key, response_path):
    path = Path(root) / 'usage_attempts' / (uuid.uuid4().hex + '.json')
    data = dict(model=model, provider=provider, stage=stage, key=key,
                started_at=time.time(), status='started', usage=None,
                response_path=str(Path(response_path).resolve()))
    save(path, data)
    return path, data, time.monotonic()

def finish(receipt, usage, finish_reason, error=None):
    path, data, tick = receipt
    data.update(ended_at=time.time(), seconds=time.monotonic()-tick,
                usage=usage, finish_reason=finish_reason,
                status='error' if error else 'completed', error_type=error)
    save(path, data)
