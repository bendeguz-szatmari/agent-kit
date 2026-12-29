"""install.sh runs with pipefail: `cmd | grep -q` can turn a match into a failure (grep exits early, cmd gets
SIGPIPE)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[2]
INSTALL_SH = KIT_DIR / "install.sh"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_runner_acl_is_removed_from_a_project_with_many_files(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    script = f"""
        source "{INSTALL_SH}"
        PROJECT="$1"
        getfacl() {{ echo "user:$RUNNER_USER:r-x"; seq 200000; }}
        setfacl() {{ echo "setfacl $*"; }}
        runuser() {{ return 1; }}
        find() {{ :; }}
        protect_project
    """

    result = subprocess.run(
        ["bash", "-c", script, "bash", str(project)], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert f"setfacl -R -x u:agentkit-runner {project}" in result.stdout


@pytest.mark.parametrize(
    "script", [INSTALL_SH, *sorted((KIT_DIR / "scripts").glob("*.sh"))], ids=lambda path: path.name
)
def test_no_pipe_into_grep_q(script: Path) -> None:
    code = [line for line in script.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]

    assert [line for line in code if re.search(r"(?<!\|)\|\s*grep\s+-\w*q", line)] == []
