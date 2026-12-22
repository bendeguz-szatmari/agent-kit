"""install.sh --no-deploy: sudoers without the deploy rule, saved and derived deploy flag (no root needed)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def bash(script: str) -> subprocess.CompletedProcess[str]:
    full = f'source "{INSTALL_SH}"\n{script}'
    return subprocess.run(["bash", "-c", full], capture_output=True, text=True, check=False)


def ok(script: str) -> str:
    result = bash(script)
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_sudoers_with_deploy_has_the_deploy_rule() -> None:
    text = ok("finalize_layout\nsudoers_text")

    assert "agentkit-runner ALL=(deploy) NOPASSWD: /usr/local/bin/agentkit-deploy check *" in text
    assert "orchestrator ALL=(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *" in text


def test_sudoers_without_deploy_has_no_deploy_rule() -> None:
    text = ok("parse_args --no-deploy\nfinalize_layout\nsudoers_text")

    assert "agentkit-deploy" not in text
    assert "orchestrator ALL=(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *" in text
    assert "Deploy is off" in text


def test_deploy_flag_is_saved_and_overridable(tmp_path: Path) -> None:
    out = ok(f"""
parse_args --no-deploy
install_conf_text >"{tmp_path}/install.conf"
DEPLOY=1
load_saved_options "{tmp_path}"
printf 'saved=%s\\n' "$DEPLOY"
parse_args --deploy
printf 'override=%s\\n' "$DEPLOY"
""")

    assert "deploy=0" in (tmp_path / "install.conf").read_text(encoding="utf-8").splitlines()
    assert "saved=0" in out
    assert "override=1" in out


def test_deploy_off_is_derived_from_a_sudoers_file_without_the_deploy_rule(tmp_path: Path) -> None:
    sudoers = tmp_path / "sudoers"
    sudoers.write_text(
        "orchi ALL=(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *\n", encoding="utf-8"
    )
    missing = tmp_path / "missing"

    out = ok(
        f'derive_install_options "{missing}" "{sudoers}" "{missing}" ""\nprintf "%s %s" "$DEPLOY" "$ORCH_USER"'
    )

    assert out == "0 orchi"
