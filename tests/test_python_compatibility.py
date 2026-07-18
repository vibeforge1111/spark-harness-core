from __future__ import annotations

import tomllib
from pathlib import Path

from packaging.specifiers import SpecifierSet


def test_package_metadata_accepts_supported_python_314() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    requires_python = str(pyproject["project"]["requires-python"])

    assert SpecifierSet(requires_python).contains("3.14.3")
