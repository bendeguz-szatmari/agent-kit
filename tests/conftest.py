"""Fixtures shared by every test suite."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

from agentkit.syslayout import LAYOUT_FILE_ENV, SystemLayout


@pytest.fixture(scope="session")
def default_layout_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("layout") / "layout.yaml"
    path.write_text(yaml.safe_dump(SystemLayout().as_dict()), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def hermetic_layout(monkeypatch: pytest.MonkeyPatch, default_layout_file: Path) -> Iterator[None]:
    """Tests see the default system layout, never a layout.yaml installed on the machine running them."""
    monkeypatch.setenv(LAYOUT_FILE_ENV, str(default_layout_file))
    yield
