"""route 解析：gateway 根地址 → 模型 OpenAI 兼容 API 路径。

移植 scripts/guide_runtime.resolve_chat_base_url 的语义，作为统一调用面
的唯一实现（P0 后 guide_runtime 薄壳逐步退役）。
"""

from __future__ import annotations

from urllib.parse import urlparse, urlunparse


def resolve_chat_api(base_url: str) -> str:
    """把 gateway 根解析到 /v1 结尾的 OpenAI 兼容地址。"""
    value = base_url.strip().rstrip("/")
    if not value:
        raise ValueError("base_url must be non-empty")
    parsed = urlparse(value)
    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        return value
    resolved_path = (path + "/v1") if path else "/v1"
    return urlunparse(parsed._replace(path=resolved_path))
