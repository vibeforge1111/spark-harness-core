from __future__ import annotations

import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from packaging.specifiers import SpecifierSet

from spark_harness_core.schemas import check_all_schemas, load_schemas, schema_dir, schema_registry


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


def test_schema_dir_uses_distribution_metadata_when_runtime_prefix_is_transient(tmp_path: Path) -> None:
    installed_schema_dir = tmp_path / "installed" / "share" / "spark-harness-core" / "schemas"
    installed_schema_dir.mkdir(parents=True)
    installed_schema = installed_schema_dir / "common-v1.schema.json"
    installed_schema.write_text("{}", encoding="utf-8")
    metadata_path = Path("../../../share/spark-harness-core/schemas/common-v1.schema.json")
    installed = SimpleNamespace(
        files=[metadata_path],
        locate_file=lambda _path: installed_schema,
    )
    installed_module = tmp_path / "installed" / "site-packages" / "spark_harness_core" / "schemas.py"

    with (
        patch.dict("os.environ", {}, clear=True),
        patch("spark_harness_core.schemas.__file__", str(installed_module)),
        patch("spark_harness_core.schemas.distribution", return_value=installed),
        patch("spark_harness_core.schemas.sys.prefix", str(tmp_path / "transient-overlay")),
    ):
        assert schema_dir() == installed_schema_dir.resolve()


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
