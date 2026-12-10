"""model-catalog 客户端：只读缓存 + template 注入（设计 §4.1）。

catalog 由 L0 管理（K8s ConfigMap），L1 只做只读缓存 + 调用面：
- 业务「换一个模型」= 改 ModelRef 类别名；
- 「换一类 API」= catalog 改 api 标注（sglang / openrouter），业务零改动；
- 模型族怪癖（K3 thinking 关闭方式、qwen enable_thinking、reasoning_effort）
  全部收敛为 catalog 的 template 声明，由本模块按类别注入。
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CATALOG_PATH = Path(__file__).resolve().parents[1] / "catalogs" / "model_catalog.yaml"
CATALOG_ENV = "SYN_MODEL_CATALOG"
BASE_URL_ENV = "MODEL_BASE_URL"  # 设计 §4.1：endpoint 永远由注入的 MODEL_BASE_URL 提供


@dataclass(frozen=True)
class ModelTemplate:
    """模型族怪癖声明（评审清单见 workspace/MODEL_CATALOG_QUIRKS_REVIEW.md）。

    thinking_param: thinking 开关注入的 dotted path（如 chat_template_kwargs.thinking）。
    reasoning_effort_param / reasoning_effort: thinking 开启时附带的发力档。
    extra: 静态注入的额外 extra_body 字段（收敛 QA_EXTRA_BODY_JSON 一类 env zoo）。
    """

    thinking_param: str | None = None
    reasoning_effort_param: str | None = None
    reasoning_effort: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelEntry:
    """一个模型类别在 catalog 中的声明。"""

    name: str
    api: str  # sglang | openrouter | anthropic —— 标注选型，业务不可见
    model: str | None = None  # 线上 wire 名；null = 用调用点的类别名原样发送
    pools: tuple[str, ...] = ()
    mode: str = "online"  # online | prefer-batch
    failover: str | None = None
    base_url: str | None = None  # null = 走 MODEL_BASE_URL / 调用点注入
    key_envs: tuple[str, ...] = ()
    timeout_seconds: float = 300.0
    template: ModelTemplate = field(default_factory=ModelTemplate)
    placeholder: bool = False  # OpenRouter 类别先注册占位（设计 §10-6）
    raw: dict[str, Any] = field(default_factory=dict)


class ModelCatalog:
    """只读缓存的 model-catalog。"""

    def __init__(self, models: dict[str, ModelEntry], aliases: dict[str, str]) -> None:
        if not models:
            raise ValueError("model catalog is empty")
        self._models = models
        self._aliases = aliases

    @classmethod
    def load(cls, path: str | Path | None = None) -> "ModelCatalog":
        source = Path(path or os.environ.get(CATALOG_ENV, "") or DEFAULT_CATALOG_PATH)
        if not source.is_file():
            raise FileNotFoundError(f"model catalog not found: {source}")
        data = _load_structured(source)
        models: dict[str, ModelEntry] = {}
        for name, raw in (data.get("models") or {}).items():
            template_raw = raw.get("template") or {}
            template = ModelTemplate(
                thinking_param=template_raw.get("thinking_param"),
                reasoning_effort_param=template_raw.get("reasoning_effort_param"),
                reasoning_effort=template_raw.get("reasoning_effort"),
                extra=dict(template_raw.get("extra") or {}),
            )
            models[name] = ModelEntry(
                name=name,
                api=str(raw.get("api") or "sglang"),
                model=raw.get("model"),
                pools=tuple(raw.get("pools") or ()),
                mode=str(raw.get("mode") or "online"),
                failover=raw.get("failover"),
                base_url=raw.get("base_url"),
                key_envs=tuple(raw.get("key_envs") or ()),
                timeout_seconds=float(raw.get("timeout_seconds") or 300.0),
                template=template,
                placeholder=bool(raw.get("placeholder")),
                raw=dict(raw),
            )
        aliases = {
            str(alias).strip(): str(target).strip()
            for alias, target in (data.get("aliases") or {}).items()
        }
        for alias, target in aliases.items():
            if target not in models:
                raise ValueError(f"catalog alias {alias!r} points at unknown model {target!r}")
        return cls(models, aliases)

    @property
    def path(self) -> Path:
        return Path(os.environ.get(CATALOG_ENV, "") or DEFAULT_CATALOG_PATH)

    def names(self) -> list[str]:
        return sorted(self._models)

    def has(self, name: str) -> bool:
        return self.resolve_name(name) in self._models

    def resolve_name(self, name: str) -> str:
        seen: set[str] = set()
        current = name.strip()
        while current in self._aliases:
            if current in seen:
                raise ValueError(f"catalog alias cycle at {current!r}")
            seen.add(current)
            current = self._aliases[current]
        return current

    def entry(self, name: str) -> ModelEntry:
        resolved = self.resolve_name(name)
        entry = self._models.get(resolved)
        if entry is None:
            raise KeyError(
                f"unknown model class {name!r}; catalog has: {', '.join(self.names())}"
            )
        return entry

    def default_mode(self, name: str) -> str:
        """catalog 声明的调用模式：prefer-batch → batch，否则 online。"""
        entry = self.entry(name)
        return "batch" if entry.mode == "prefer-batch" else "online"

    def resolve_base_url(self, name: str, explicit: str | None = None) -> str:
        """endpoint 解析顺序：调用点显式 > MODEL_BASE_URL > catalog > 报错。

        P0 双轨期调用点显式值优先（与旧脚本 --base-url 对齐）；L0 model-hub
        上线后调用点不再传，统一收敛到 MODEL_BASE_URL（设计 §4.1）。
        """
        for candidate in (explicit, os.environ.get(BASE_URL_ENV), self.entry(name).base_url):
            value = (candidate or "").strip()
            if value:
                return value
        raise ValueError(
            f"no endpoint for {name!r}: pass base_url, set {BASE_URL_ENV}, "
            "or declare base_url in the catalog"
        )

    def apply_template(
        self,
        name: str,
        extra_body: dict[str, Any] | None,
        *,
        thinking: bool | None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """按类别注入怪癖参数，返回新的 extra_body（不修改入参）。"""
        entry = self.entry(name)
        merged: dict[str, Any] = copy.deepcopy(entry.template.extra)
        if extra_body:
            deep_merge(merged, copy.deepcopy(dict(extra_body)))
        template = entry.template
        if thinking is not None and template.thinking_param:
            set_dotted(merged, template.thinking_param, thinking)
        if thinking and template.reasoning_effort_param and template.reasoning_effort:
            set_dotted(
                merged,
                template.reasoning_effort_param,
                reasoning_effort or template.reasoning_effort,
            )
        return merged


def set_dotted(target: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    node = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def _load_structured(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix in {".yaml", ".yml"}:
        import yaml

        data = yaml.safe_load(text)
    else:
        import json

        data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"model catalog must be a mapping: {path}")
    return data
