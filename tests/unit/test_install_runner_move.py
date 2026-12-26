"""Moving the runner root (scripts/runner-move.sh): checks, the move itself and going on after an interruption."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"
# Copy as between two file systems, although both directories are in tmp_path.
OTHER_FS = "same_filesystem() { return 1; }\n"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def bash(script: str, *args: object) -> subprocess.CompletedProcess[str]:
    full = f'source "{INSTALL_SH}"\n{script}'
    return subprocess.run(
        ["bash", "-c", full, "bash", *map(str, args)], capture_output=True, text=True, check=False
    )


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    old, new = tmp_path / "old", tmp_path / "big" / "runner"
    (old / "bin").mkdir(parents=True)
    (old / "secret").write_text("login", encoding="utf-8")
    (old / "secret").chmod(0o600)
    (old / "bin" / "tool").symlink_to(old / "secret")  # absolute, like ~/.local/bin/claude
    new.parent.mkdir()
    return old, new


def assert_moved(old: Path, new: Path) -> None:
    assert new.is_dir() and not new.is_symlink()
    assert old.is_symlink() and old.readlink() == new
    assert (new / "secret").stat().st_mode & 0o777 == 0o600
    assert (new / "bin" / "tool").read_text(encoding="utf-8") == "login"
    assert not Path(f"{new}.agentkit-move").exists()


@pytest.mark.parametrize("prelude", ["", OTHER_FS])
def test_move_and_move_back(roots: tuple[Path, Path], prelude: str) -> None:
    old, new = roots
    script = f'{prelude}check_move_target "$1" "$2" && move_runner_data "$1" "$2" && rm -rf "$1.agentkit-old"'

    first = bash(script, old, new)
    assert first.returncode == 0, first.stderr
    assert_moved(old, new)

    back = bash(script, new, old)
    assert back.returncode == 0, back.stderr
    assert_moved(new, old)


@pytest.mark.parametrize("prelude", ["", OTHER_FS])
@pytest.mark.parametrize("fail_at", [1, 2, 3, 4])
def test_an_interrupted_move_goes_on(roots: tuple[Path, Path], prelude: str, fail_at: int) -> None:
    """The n-th changing command kills the shell before it runs; the same command then finishes the move."""
    old, new = roots
    killer = "n=0\n" + "".join(
        f'{tool}() {{ n=$((n + 1)); [[ $n -ne {fail_at} ]] || kill -9 $$; command {tool} "$@"; }}\n'
        for tool in ("mv", "ln", "cp")
    )

    bash(f'{prelude}{killer}move_runner_data "$1" "$2"', old, new)
    result = bash(f'{prelude}move_runner_data "$1" "$2"', old, new)

    assert result.returncode == 0, result.stderr
    assert_moved(old, new)


def test_a_failed_copy_leaves_the_old_root(roots: tuple[Path, Path]) -> None:
    old, new = roots
    result = bash(f'{OTHER_FS}cp() {{ mkdir "$3"; return 1; }}\nmove_runner_data "$1" "$2"', old, new)

    assert result.returncode != 0
    assert (old / "secret").is_file() and not old.is_symlink()
    assert list(new.parent.iterdir()) == []


def test_bad_targets_are_refused(roots: tuple[Path, Path], tmp_path: Path) -> None:
    old, new = roots
    used = tmp_path / "used"
    used.mkdir()
    (used / "file").touch()
    link = tmp_path / "link"
    link.symlink_to(used)
    cases = [
        (old / "inside", "", "one is inside the other"),
        (used, "", "not an empty directory"),
        (link, "", "is a symlink"),
        (Path("/proc"), "", "is a mount point"),
        (new, f"{OTHER_FS}free_bytes() {{ echo 10; }}\n", "not enough space"),
    ]
    for target, prelude, message in cases:
        result = bash(f'{prelude}check_move_target "$1" "$2"', old, target)
        assert result.returncode != 0 and message in result.stderr, (target, result.stderr)
    assert (old / "secret").is_file()


def test_config_files_name_the_new_root(tmp_path: Path) -> None:
    (tmp_path / "runner.yaml").write_text(
        "runner_user: r\nrunner_root: /a/old\nexchange_root: /a/old-x\nenv_file: /a/old/runner.env\n",
        encoding="utf-8",
    )
    (tmp_path / "layout.yaml").write_text("prefix: /opt/a\nrunner_root: /a/old\n", encoding="utf-8")

    result = bash('CONFIG_DIR="$1"\nrewrite_runner_root /a/old /b/new', tmp_path)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "runner.yaml").read_text(encoding="utf-8") == (
        "runner_user: r\nrunner_root: /b/new\nexchange_root: /a/old-x\nenv_file: /b/new/runner.env\n"
    )
    assert "runner_root: /b/new\n" in (tmp_path / "layout.yaml").read_text(encoding="utf-8")
