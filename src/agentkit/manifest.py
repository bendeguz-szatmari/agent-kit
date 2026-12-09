"""Artifact manifests: write once after a build, verify before every deploy."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MANIFEST = "manifest.json"
_CHUNK = 1 << 20


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_tree(root: Path) -> dict[str, str]:
    """SHA-256 of every regular file under root (relative POSIX paths), excluding the manifest."""
    return {
        p.relative_to(root).as_posix(): sha256_file(p)
        for p in sorted(root.rglob("*"))
        if p.is_file() and not p.is_symlink() and p.relative_to(root).as_posix() != MANIFEST
    }


def irregular_entries(root: Path) -> list[str]:
    """Relative paths under root that are symlinks or neither regular files nor directories."""
    found: list[str] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in (*dirs, *files):
            path = Path(current) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode) or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                found.append(path.relative_to(root).as_posix())
    return sorted(found)


def build_manifest(
    version: str, tag: str, commit_sha: str, built_at: str, toolchain: dict[str, str], files: dict[str, str]
) -> dict[str, Any]:
    return {
        "version": version,
        "tag": tag,
        "commit_sha": commit_sha,
        "built_at": built_at,
        "toolchain": dict(sorted(toolchain.items())),
        "files": dict(sorted(files.items())),
    }


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()


def write_manifest(artifact_dir: Path, manifest: dict[str, Any]) -> str:
    data = manifest_bytes(manifest)
    (artifact_dir / MANIFEST).write_bytes(data)
    return sha256_bytes(data)


@dataclass(frozen=True)
class Verification:
    ok: bool
    problems: tuple[str, ...]
    manifest: dict[str, Any] | None = None


def verify_artifact(artifact_dir: Path, expected_manifest_sha: str, version: str) -> Verification:
    """Refuse if the manifest changed, any file was added/removed/modified, or the version differs."""
    if artifact_dir.is_symlink() or not artifact_dir.is_dir():
        return Verification(False, (f"{artifact_dir} is not a directory",))
    irregular = [f"symlink or special file: {name}" for name in irregular_entries(artifact_dir)]
    if irregular:
        return Verification(False, tuple(irregular))
    manifest_file = artifact_dir / MANIFEST
    if not manifest_file.is_file():
        return Verification(False, (f"no manifest in {artifact_dir}",))
    raw = manifest_file.read_bytes()
    problems: list[str] = []
    if not expected_manifest_sha:
        problems.append("no recorded manifest checksum for this version")
    elif sha256_bytes(raw) != expected_manifest_sha:
        problems.append("manifest.json checksum differs from the recorded build")
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError:
        return Verification(False, (*problems, "manifest.json is not valid JSON"))
    if manifest.get("version") != version:
        problems.append(f"manifest version {manifest.get('version')!r} != {version!r}")
    expected: dict[str, str] = manifest.get("files", {})
    actual = hash_tree(artifact_dir)
    for name in sorted(set(expected) | set(actual)):
        if name not in actual:
            problems.append(f"missing file: {name}")
        elif name not in expected:
            problems.append(f"unexpected file: {name}")
        elif expected[name] != actual[name]:
            problems.append(f"checksum mismatch: {name}")
    return Verification(not problems, tuple(problems), manifest)
