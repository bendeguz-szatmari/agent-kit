"""Tests for agentkit.manifest."""

from __future__ import annotations

import json
from pathlib import Path

from agentkit.manifest import MANIFEST, build_manifest, hash_tree, verify_artifact, write_manifest

VERSION = "1.2.3"


def make_artifact(root: Path) -> str:
    (root / "lib").mkdir(parents=True)
    (root / "app.jar").write_bytes(b"jar-bytes")
    (root / "lib" / "dep.txt").write_text("dep", encoding="utf-8")
    manifest = build_manifest(VERSION, "v1.2.3", "abc123", "2026-12-01T00:00:00+00:00", {}, hash_tree(root))
    return write_manifest(root, manifest)


def test_write_then_verify_is_ok(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)

    result = verify_artifact(tmp_path, sha, VERSION)

    assert result.ok, result.problems
    assert result.manifest is not None
    assert set(result.manifest["files"]) == {"app.jar", "lib/dep.txt"}


def test_tampered_file_is_refused(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)
    (tmp_path / "app.jar").write_bytes(b"evil")

    result = verify_artifact(tmp_path, sha, VERSION)

    assert not result.ok
    assert "checksum mismatch: app.jar" in result.problems


def test_extra_file_is_refused(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)
    (tmp_path / "extra.sh").write_text("x", encoding="utf-8")

    result = verify_artifact(tmp_path, sha, VERSION)

    assert not result.ok
    assert "unexpected file: extra.sh" in result.problems


def test_missing_file_is_refused(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)
    (tmp_path / "lib" / "dep.txt").unlink()

    assert "missing file: lib/dep.txt" in verify_artifact(tmp_path, sha, VERSION).problems


def test_edited_manifest_is_refused(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)
    (tmp_path / "app.jar").write_bytes(b"evil")
    manifest_path = tmp_path / MANIFEST
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    rehashed = {**data, "files": hash_tree(tmp_path)}
    manifest_path.write_text(json.dumps(rehashed), encoding="utf-8")

    result = verify_artifact(tmp_path, sha, VERSION)

    assert not result.ok
    assert any("manifest.json checksum differs" in p for p in result.problems)


def test_wrong_version_is_refused(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)

    result = verify_artifact(tmp_path, sha, "9.9.9")

    assert not result.ok
    assert any("manifest version" in p for p in result.problems)


def test_missing_manifest_or_checksum_is_refused(tmp_path: Path) -> None:
    assert not verify_artifact(tmp_path, "x", VERSION).ok
    make_artifact(tmp_path)
    assert not verify_artifact(tmp_path, "", VERSION).ok


def test_symlink_in_artifact_is_reported(tmp_path: Path) -> None:
    sha = make_artifact(tmp_path)
    (tmp_path / "lib" / "key").symlink_to("/etc/hostname")

    result = verify_artifact(tmp_path, sha, VERSION)

    assert not result.ok
    assert "symlink or special file: lib/key" in result.problems


def test_fifo_in_artifact_is_reported(tmp_path: Path) -> None:
    import os

    sha = make_artifact(tmp_path)
    os.mkfifo(tmp_path / "pipe")

    result = verify_artifact(tmp_path, sha, VERSION)

    assert result.problems == ("symlink or special file: pipe",)
