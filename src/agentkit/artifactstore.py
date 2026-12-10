"""Deploy-owned artifact copies: production gets exactly the bytes staging got.

The first deploy of a version copies `.agents/artifacts/<version>/` (agent-owned) into the deploy user's
state directory without following symlinks (directory fds + O_NOFOLLOW), verifies the COPY against the
expected manifest checksum and pins that checksum next to it. Every later deploy of the version uses the
copy as-is after re-verifying it; it is never re-copied.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from agentkit.manifest import verify_artifact

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def path_flags() -> int:
    """Flags for opening an intermediate directory without following a symlink.

    Linux: O_PATH (needs only search permission). Elsewhere O_PATH does not exist: O_SEARCH where the
    platform's os module exposes it (search-only access mode), else O_RDONLY. O_DIRECTORY | O_NOFOLLOW is
    kept in every variant, so a symlink is refused at each step on every platform."""
    nofollow_dir = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    o_path = getattr(os, "O_PATH", None)
    if o_path is not None:
        return int(o_path) | nofollow_dir
    o_search = getattr(os, "O_SEARCH", None)
    if o_search is not None:
        return int(o_search) | nofollow_dir
    return os.O_RDONLY | nofollow_dir


PATH_FLAGS = path_flags()
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
DIR_MODE = 0o755
FILE_MODE = 0o644
PIN_SUFFIX = ".manifest.sha256"
COPY_CHUNK_BYTES = 1024 * 1024


class ArtifactError(Exception):
    pass


@dataclass(frozen=True)
class StagedArtifact:
    path: Path
    manifest_sha: str


def copy_tree_nofollow(src: Path, dest: Path) -> None:
    """Copy a directory tree; refuse symlinks and anything that is not a regular file or directory."""
    try:
        fd = os.open(src, DIR_FLAGS)
    except OSError as exc:
        raise ArtifactError(f"{src} is not a plain directory (symlink or missing): {exc.strerror}") from exc
    try:
        _copy_dir(fd, dest, src.name)
    finally:
        os.close(fd)


def open_beneath(base: Path, parts: tuple[str, ...]) -> int:
    """Open base/parts[0]/.../parts[-1] as a readable directory fd without following a symlink at any step.

    Intermediate directories are opened with PATH_FLAGS (O_PATH on Linux, which needs only search (x)
    permission: the orchestrator has traverse-only access to the runner's root by design). The final directory is opened
    for reading so files can be opened relative to it."""
    for part in parts:
        if part in ("", ".", "..") or "/" in part:
            raise ArtifactError(f"invalid path component: {part!r}")
    if not parts:
        return _open_dir(base, DIR_FLAGS, None, str(base))
    path_mode = path_flags()
    fd = _open_dir(base, path_mode, None, str(base))
    for index, part in enumerate(parts):
        flags = DIR_FLAGS if index == len(parts) - 1 else path_mode
        try:
            child = _open_dir(part, flags, fd, f"{part} under {base}")
        finally:
            os.close(fd)
        fd = child
    return fd


def _open_dir(path: Path | str, flags: int, dir_fd: int | None, label: str) -> int:
    try:
        return os.open(path, flags, dir_fd=dir_fd)
    except OSError as exc:
        raise ArtifactError(f"{label} is not a plain directory: {exc.strerror}") from exc


def copy_tree_from_fd(dir_fd: int, dest: Path, label: str) -> None:
    """Like copy_tree_nofollow, for a directory already opened without following symlinks."""
    _copy_dir(dir_fd, dest, label)


def copy_file_at(dir_fd: int, name: str, dest: Path, label: str, max_bytes: int | None = None) -> None:
    """Copy the regular file `name` in dir_fd to dest (must not exist); refuse symlinks/special files and,
    with max_bytes, files larger than that (dest is removed again)."""
    _copy_file(dir_fd, name, dest, label, max_bytes)


def copy_file_nofollow(src: Path, dest: Path) -> None:
    fd = os.open(src.parent, DIR_FLAGS)
    try:
        _copy_file(fd, src.name, dest, str(src))
    finally:
        os.close(fd)


def _copy_dir(dir_fd: int, dest: Path, label: str) -> None:
    dest.mkdir(mode=DIR_MODE)
    dest.chmod(DIR_MODE)
    for name in sorted(os.listdir(dir_fd)):
        mode = os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            _copy_subdir(dir_fd, name, dest / name, f"{label}/{name}")
        elif stat.S_ISREG(mode):
            _copy_file(dir_fd, name, dest / name, f"{label}/{name}")
        else:
            raise ArtifactError(f"{label}/{name} is a symlink or special file; artifacts must be regular files")


def _copy_subdir(parent_fd: int, name: str, dest: Path, label: str) -> None:
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    except OSError as exc:
        raise ArtifactError(f"{label} changed while copying: {exc.strerror}") from exc
    try:
        _copy_dir(fd, dest, label)
    finally:
        os.close(fd)


def _copy_file(dir_fd: int, name: str, dest: Path, label: str, max_bytes: int | None = None) -> None:
    try:
        fd = os.open(name, FILE_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        raise ArtifactError(f"{label} is not a regular file: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ArtifactError(f"{label} is not a regular file")
        if max_bytes is not None and info.st_size > max_bytes:
            raise ArtifactError(f"{label} is {info.st_size} bytes, over the limit of {max_bytes}")
        with dest.open("xb") as target:
            try:
                _copy_bounded(source, target, label, max_bytes)
            except ArtifactError:
                dest.unlink(missing_ok=True)
                raise
    dest.chmod(FILE_MODE)


def _copy_bounded(source: BinaryIO, target: BinaryIO, label: str, max_bytes: int | None) -> None:
    """copyfileobj that stops once more than max_bytes were read (the file may grow while copying)."""
    if max_bytes is None:
        shutil.copyfileobj(source, target)
        return
    copied = 0
    while chunk := source.read(COPY_CHUNK_BYTES):
        copied += len(chunk)
        if copied > max_bytes:
            raise ArtifactError(f"{label} grew over the limit of {max_bytes} bytes while copying")
        target.write(chunk)


@dataclass(frozen=True)
class ArtifactStore:
    root: Path

    def _pin(self, version: str) -> Path:
        return self.root / f"{version}{PIN_SUFFIX}"

    def get(self, version: str) -> StagedArtifact | None:
        path, pin = self.root / version, self._pin(version)
        if not path.is_dir() or not pin.is_file():
            return None
        return StagedArtifact(path, pin.read_text(encoding="utf-8").strip())

    def stage(self, source: Path, version: str, expected_sha: str) -> StagedArtifact:
        """Copy source into the store, verify the copy, pin its checksum, then publish it atomically."""
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(DIR_MODE)
        tmp = Path(tempfile.mkdtemp(prefix=f".staging-{version}-", dir=self.root))
        try:
            copy = tmp / version
            copy_tree_nofollow(source, copy)
            verification = verify_artifact(copy, expected_sha, version)
            if not verification.ok:
                raise ArtifactError("artifact verification failed: " + "; ".join(verification.problems))
            pin = self._pin(version)
            pin.write_text(expected_sha + "\n", encoding="utf-8")
            pin.chmod(FILE_MODE)
            copy.rename(self.root / version)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        return StagedArtifact(self.root / version, expected_sha)
