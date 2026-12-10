"""Bundle fetches from the runner verify objects and never recurse into submodules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from agentkit.gitops import Git
from agentkit.procs import Result


class RecordingRunner:
    def __init__(self) -> None:
        self.argvs: list[list[str]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout: float = 0,
        stdin: str | None = None,
        log_file: Path | None = None,
        check: bool = False,
    ) -> Result:
        self.argvs.append(list(argv))
        return Result(tuple(argv), 0)


def test_fetch_bundle_enables_fsck_and_disables_submodule_recursion(tmp_path: Path) -> None:
    # Arrange
    runner = RecordingRunner()

    # Act
    Git(runner, tmp_path).fetch_bundle(tmp_path / "x.bundle", "+refs/heads/a:refs/heads/a")

    # Assert
    (argv,) = runner.argvs
    fetch = argv.index("fetch")
    assert argv[1:fetch] == [
        "-c", "transfer.fsckObjects=true", "-c", "fetch.fsckObjects=true", "-c", "fetch.recurseSubmodules=false"
    ]  # fmt: skip
    assert argv[-2:] == [str(tmp_path / "x.bundle"), "+refs/heads/a:refs/heads/a"]


def test_first_parent_shas_parses_rev_list(tmp_path: Path) -> None:
    class RevList(RecordingRunner):
        def run(self, argv: Sequence[str], **_kwargs: object) -> Result:  # type: ignore[override]
            self.argvs.append(list(argv))
            return Result(tuple(argv), 0, stdout="aaa\nbbb\n")

    runner = RevList()

    shas = Git(runner, tmp_path).first_parent_shas("origin/main")

    assert shas == frozenset({"aaa", "bbb"})
    assert runner.argvs == [["git", "rev-list", "--first-parent", "origin/main"]]
