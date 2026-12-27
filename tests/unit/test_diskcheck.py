"""Tests for agentkit.diskcheck."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentkit.diskcheck import disk_usages


def fake_usage(monkeypatch: pytest.MonkeyPatch, total: int, used: int, free: int) -> None:
    usage = SimpleNamespace(total=total, used=used, free=free)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage)


def test_paths_on_one_disk_are_reported_once(tmp_path: Path) -> None:
    (tmp_path / "other").mkdir()

    usages = disk_usages([tmp_path, tmp_path / "other"])

    assert [u.path for u in usages] == [tmp_path]


def test_a_missing_directory_counts_for_its_parents_disk(tmp_path: Path) -> None:
    missing = tmp_path / "runner" / "demo"

    assert [u.path for u in disk_usages([missing])] == [missing]


def test_percent_leaves_out_the_blocks_reserved_for_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_usage(monkeypatch, total=100, used=90, free=5)

    (usage,) = disk_usages([tmp_path])

    assert usage.used_percent == pytest.approx(100 * 90 / 95)
    assert usage.free_bytes == 5


def test_an_unreadable_disk_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(path: Path) -> None:
        raise OSError("stale file handle")

    monkeypatch.setattr(shutil, "disk_usage", fail)

    assert disk_usages([tmp_path]) == []
