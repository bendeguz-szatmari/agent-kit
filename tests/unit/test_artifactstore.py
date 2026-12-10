"""Tests for agentkit.artifactstore: no-follow copies, verified staging, copies never re-made."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from agentkit.artifactstore import ArtifactError, ArtifactStore, copy_tree_nofollow
from agentkit.manifest import build_manifest, hash_tree, write_manifest

VERSION = "1.2.3"


def make_artifact(root: Path) -> str:
    (root / "lib").mkdir(parents=True)
    (root / "app.txt").write_text("app", encoding="utf-8")
    (root / "lib" / "dep.txt").write_text("dep", encoding="utf-8")
    manifest = build_manifest(VERSION, "v1.2.3", "abc", "2026-12-01T00:00:00+00:00", {}, hash_tree(root))
    return write_manifest(root, manifest)


def test_copy_refuses_nested_symlink(tmp_path: Path) -> None:
    make_artifact(tmp_path / "src")
    (tmp_path / "src" / "lib" / "link").symlink_to(tmp_path / "src" / "app.txt")

    with pytest.raises(ArtifactError, match="lib/link is a symlink"):
        copy_tree_nofollow(tmp_path / "src", tmp_path / "dest")


def test_copy_refuses_fifo(tmp_path: Path) -> None:
    make_artifact(tmp_path / "src")
    os.mkfifo(tmp_path / "src" / "pipe")

    with pytest.raises(ArtifactError, match="special file"):
        copy_tree_nofollow(tmp_path / "src", tmp_path / "dest")


def test_copy_refuses_symlinked_root(tmp_path: Path) -> None:
    make_artifact(tmp_path / "real")
    (tmp_path / "src").symlink_to(tmp_path / "real")

    with pytest.raises(ArtifactError, match="not a plain directory"):
        copy_tree_nofollow(tmp_path / "src", tmp_path / "dest")


def test_stage_verifies_copy_and_pins_checksum(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path / "src")
    store = ArtifactStore(tmp_path / "store")

    staged = store.stage(tmp_path / "src", VERSION, sha)

    assert store.get(VERSION) == staged
    assert staged.manifest_sha == sha
    assert (staged.path / "lib" / "dep.txt").read_text(encoding="utf-8") == "dep"


def test_stage_with_wrong_checksum_leaves_nothing(tmp_path: Path) -> None:
    make_artifact(tmp_path / "src")
    store = ArtifactStore(tmp_path / "store")

    with pytest.raises(ArtifactError, match="checksum differs"):
        store.stage(tmp_path / "src", VERSION, "0" * 64)

    assert store.get(VERSION) is None
    assert list((tmp_path / "store").iterdir()) == []


def test_open_beneath_traverses_directories_without_read_permission(tmp_path: Path) -> None:
    # Arrange: like the runner root, the middle directory grants search (x) but not read (r)
    from agentkit.artifactstore import open_beneath

    middle = tmp_path / "runner-root"
    (middle / "project" / "outbox").mkdir(parents=True)
    (middle / "project" / "outbox" / "x.bundle").write_text("data", encoding="utf-8")
    middle.chmod(0o311)
    try:
        # Act
        fd = open_beneath(tmp_path, ("runner-root", "project", "outbox"))
        try:
            names = os.listdir(fd)
        finally:
            os.close(fd)
    finally:
        middle.chmod(0o755)

    # Assert
    assert names == ["x.bundle"]


def test_open_beneath_still_refuses_a_symlinked_component(tmp_path: Path) -> None:
    from agentkit.artifactstore import ArtifactError, open_beneath

    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")

    with pytest.raises(ArtifactError):
        open_beneath(tmp_path, ("link",))


@pytest.fixture
def without_o_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate macOS/BSD: the os module has no O_PATH (and no O_SEARCH, the most restrictive fallback)."""
    monkeypatch.delattr(os, "O_PATH", raising=False)
    monkeypatch.delattr(os, "O_SEARCH", raising=False)


@pytest.mark.usefixtures("without_o_path")
def test_path_flags_fall_back_to_rdonly_nofollow_directory_without_o_path() -> None:
    from agentkit.artifactstore import path_flags

    flags = path_flags()

    assert flags == os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@pytest.mark.usefixtures("without_o_path")
def test_open_beneath_works_without_o_path(tmp_path: Path) -> None:
    from agentkit.artifactstore import open_beneath

    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "f").write_text("x", encoding="utf-8")

    fd = open_beneath(tmp_path, ("a", "b", "c"))
    try:
        names = os.listdir(fd)
    finally:
        os.close(fd)

    assert names == ["f"]


@pytest.mark.usefixtures("without_o_path")
@pytest.mark.parametrize("parts", [("link",), ("link", "inner"), ("a", "link", "inner")])
def test_open_beneath_refuses_symlinks_without_o_path(tmp_path: Path, parts: tuple[str, ...]) -> None:
    from agentkit.artifactstore import ArtifactError, open_beneath

    (tmp_path / "real" / "inner").mkdir(parents=True)
    (tmp_path / "a").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    (tmp_path / "a" / "link").symlink_to(tmp_path / "real")

    with pytest.raises(ArtifactError):
        open_beneath(tmp_path, parts)


def test_open_beneath_refuses_an_intermediate_symlink(tmp_path: Path) -> None:
    from agentkit.artifactstore import ArtifactError, open_beneath

    (tmp_path / "real" / "inner").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")

    with pytest.raises(ArtifactError):
        open_beneath(tmp_path, ("link", "inner"))


def test_agentkit_imports_on_a_platform_without_o_path() -> None:
    # A fresh interpreter (no module reloads in this process) with os.O_PATH removed before any import.
    import subprocess
    import sys

    code = (
        "import os\n"
        "for name in ('O_PATH', 'O_SEARCH'):\n"
        "    if hasattr(os, name): delattr(os, name)\n"
        "import importlib, pkgutil, agentkit\n"
        "for mod in pkgutil.iter_modules(agentkit.__path__):\n"
        "    importlib.import_module('agentkit.' + mod.name)\n"
        "from agentkit.artifactstore import PATH_FLAGS\n"
        "assert PATH_FLAGS & os.O_NOFOLLOW and PATH_FLAGS & os.O_DIRECTORY\n"
    )

    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
