from __future__ import annotations

import json
import os
import sys
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


class SchemaValidationError(ValueError):
    """Raised when a Spark harness object does not satisfy its contract."""


def _distribution_schema_dir() -> Path | None:
    """Locate data-files relative to the installed Harness distribution.

    ``sys.prefix`` can point at a transient overlay when callers use tools such
    as ``uv run --with``. Distribution metadata remains anchored to the wheel
    that actually supplied this module, so prefer its recorded data-file path.
    """

    try:
        installed = distribution("spark-harness-core")
    except PackageNotFoundError:
        return None

    for relative_path in installed.files or ():
        candidate = Path(str(relative_path))
        if (
            candidate.name.endswith(".schema.json")
            and candidate.parent.name == "schemas"
            and candidate.parent.parent.name == "spark-harness-core"
        ):
            directory = Path(installed.locate_file(relative_path)).resolve().parent
            if directory.is_dir():
                return directory
    return None


def schema_dir() -> Path:
    configured = os.environ.get("SPARK_HARNESS_SCHEMA_DIR")
    if configured:
        return Path(configured)
    source_checkout = Path(__file__).resolve().parents[2] / "schemas"
    if source_checkout.is_dir():
        return source_checkout
    installed_distribution = _distribution_schema_dir()
    if installed_distribution is not None:
        return installed_distribution
    return Path(sys.prefix) / "share" / "spark-harness-core" / "schemas"


@lru_cache(maxsize=1)
def load_schemas() -> dict[str, dict[str, Any]]:
    schemas: dict[str, dict[str, Any]] = {}
    directory = schema_dir()
    paths = sorted(directory.glob("*.schema.json"))
    if not paths:
        raise FileNotFoundError(f"no Spark Harness schema documents found in {directory}")
    for path in paths:
        with path.open("r", encoding="utf-8") as handle:
            schema = json.load(handle)
        schemas[path.name] = schema
        schemas[schema["$id"]] = schema
    return schemas


def load_schema(name_or_id: str) -> dict[str, Any]:
    schemas = load_schemas()
    if name_or_id in schemas:
        return schemas[name_or_id]
    filename = name_or_id
    if not filename.endswith(".schema.json"):
        filename = f"{filename}.schema.json"
    if filename in schemas:
        return schemas[filename]
    raise KeyError(f"unknown Spark harness schema: {name_or_id}")


@lru_cache(maxsize=1)
def schema_registry() -> Registry:
    registry = Registry()
    seen: set[str] = set()
    for schema in load_schemas().values():
        schema_id = schema["$id"]
        if schema_id in seen:
            continue
        seen.add(schema_id)
        resource = Resource.from_contents(schema, default_specification=DRAFT202012)
        registry = registry.with_resource(schema_id, resource)
    return registry


def check_all_schemas() -> None:
    seen: set[str] = set()
    for schema in load_schemas().values():
        schema_id = schema["$id"]
        if schema_id in seen:
            continue
        seen.add(schema_id)
        Draft202012Validator.check_schema(schema)


def validate_instance(schema_name_or_id: str, instance: dict[str, Any]) -> dict[str, Any]:
    schema = load_schema(schema_name_or_id)
    return validate_schema_ref(schema["$id"], instance)


def validate_schema_ref(schema_ref: str, instance: dict[str, Any]) -> dict[str, Any]:
    schema = {"$schema": "https://json-schema.org/draft/2020-12/schema", "$ref": schema_ref}
    validator = Draft202012Validator(schema, registry=schema_registry())
    errors = sorted(validator.iter_errors(instance), key=lambda error: list(error.path))
    if errors:
        details = "; ".join(
            f"{'/'.join(str(part) for part in error.path) or '<root>'}: {error.message}"
            for error in errors[:5]
        )
        raise SchemaValidationError(details)
    return instance


def list_schema_ids() -> list[str]:
    seen: set[str] = set()
    ids: list[str] = []
    for schema in load_schemas().values():
        schema_id = schema["$id"]
        if schema_id not in seen:
            seen.add(schema_id)
            ids.append(schema_id)
    return sorted(ids)
