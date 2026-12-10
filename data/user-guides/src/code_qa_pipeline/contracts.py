from __future__ import annotations

import json
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource


SCHEMA_FILES = {
    "pipeline_config": "pipeline_config.schema.json",
    "user_guide_cot_config": "user_guide_cot_config.schema.json",
    "user_guide_pipeline_config": "user_guide_pipeline_config.schema.json",
    "user_guide_final_sample": "user_guide_final_sample.schema.json",
    "retained_qa": "retained_qa.schema.json",
    "verification_result": "verification_result.schema.json",
    "repair_result": "repair_result.schema.json",
    "final_sample": "final_sample.schema.json",
}


class ContractError(ValueError):
    pass


@lru_cache(maxsize=1)
def _schema_dir() -> Path:
    candidates = [
        Path(__file__).resolve().parents[1] / "schemas",
        Path(__file__).resolve().parents[2] / "schemas",
        Path(sys.prefix).resolve() / "schemas",
    ]
    for candidate in candidates:
        if all((candidate / file_name).is_file() for file_name in SCHEMA_FILES.values()):
            return candidate
    searched = ", ".join(str(item) for item in candidates)
    raise ContractError(f"Installed JSON schemas are missing; searched: {searched}")


@lru_cache(maxsize=1)
def _schemas() -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name, file_name in SCHEMA_FILES.items():
        path = _schema_dir() / file_name
        with path.open("r", encoding="utf-8") as handle:
            schema = json.load(handle)
        if not isinstance(schema, dict):
            raise ContractError(f"Schema {path} is not a JSON object")
        Draft202012Validator.check_schema(schema)
        result[name] = schema
    return result


@lru_cache(maxsize=1)
def _registry() -> Registry:
    registry = Registry()
    for schema in _schemas().values():
        registry = registry.with_resource(
            str(schema["$id"]),
            Resource.from_contents(schema),
        )
    return registry


def schema(name: str) -> dict[str, Any]:
    try:
        return _schemas()[name]
    except KeyError as exc:
        raise ContractError(f"Unknown contract {name!r}") from exc


def validate_contract(name: str, value: Any) -> None:
    validator = Draft202012Validator(schema(name), registry=_registry())
    errors = sorted(validator.iter_errors(value), key=lambda item: list(item.absolute_path))
    if not errors:
        return
    messages = []
    for error in errors[:12]:
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        messages.append(f"{location}: {error.message}")
    suffix = f" (+{len(errors) - 12} more)" if len(errors) > 12 else ""
    raise ContractError(f"{name} contract violation: {'; '.join(messages)}{suffix}")
