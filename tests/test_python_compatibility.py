from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from packaging.specifiers import SpecifierSet

from spark_harness_core.schemas import check_all_schemas, load_schemas, schema_registry


def test_package_metadata_accepts_supported_python_314() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    requires_python = str(pyproject["project"]["requires-python"])

    assert SpecifierSet(requires_python).contains("3.14.3")


def test_wheel_metadata_installs_canonical_schema_documents() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    data_files = pyproject["tool"]["setuptools"]["data-files"]

    assert data_files["share/spark-harness-core/schemas"] == ["schemas/*.schema.json"]
    assert len(list((root / "schemas").glob("*.schema.json"))) == 20


def test_schema_validation_fails_closed_when_distribution_has_no_schemas(tmp_path: Path) -> None:
    load_schemas.cache_clear()
    schema_registry.cache_clear()
    try:
        with patch.dict("os.environ", {"SPARK_HARNESS_SCHEMA_DIR": str(tmp_path)}):
            with pytest.raises(FileNotFoundError, match="no Spark Harness schema documents"):
                check_all_schemas()
    finally:
        load_schemas.cache_clear()
        schema_registry.cache_clear()
