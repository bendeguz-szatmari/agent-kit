"""install.sh --update helpers (scripts/update.sh): saved options, derivation, overrides (no root needed)."""

from __future__ import annotations

import fcntl
import json
import re
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[2]
INSTALL_SH = KIT_DIR / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")


def bash(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run `script` with install.sh's functions defined (sourcing it does not run main)."""
    full = f'source "{INSTALL_SH}"\n{script}'
    return subprocess.run(["bash", "-c", full, "bash", *args], capture_output=True, text=True, check=False)


def ok(script: str, *args: str) -> str:
    result = bash(script, *args)
    assert result.returncode == 0, result.stderr
    return result.stdout


def show(*keys: str) -> str:
    return "".join(
        f'printf "%s=%s|%s\\n" {key} "$(option_value {key})" "${{OPTION_SOURCE[{key}]:-default}}"\n'
        for key in keys
    )


def parse(output: str) -> dict[str, tuple[str, str]]:
    result: dict[str, tuple[str, str]] = {}
    for line in output.splitlines():
        key, _, rest = line.partition("=")
        value, _, source = rest.rpartition("|")
        result[key] = (value, source)
    return result


def write_conf(path: Path, **values: str) -> None:
    path.write_text("# comment\n\n" + "".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")


def test_install_conf_round_trip(tmp_path: Path) -> None:
    script = f"""
ORCH_USER=orchi DEPLOY_USER=dep DEPLOY_HOME=/srv/dep RUNNER_DOCKER=0 DOCKER_DATA_DIR=/data/docker RUNNER_MEMORY=8G
INSTALL_CLAUDE=1 EXTRA_PACKAGES=(openjdk-21-jdk nodejs)
install_conf_text >"{tmp_path}/install.conf"
ORCH_USER=x DEPLOY_USER=y DEPLOY_HOME="" RUNNER_DOCKER=1 DOCKER_DATA_DIR=""
RUNNER_MEMORY=75% INSTALL_CLAUDE=0 EXTRA_PACKAGES=()
load_install_conf "{tmp_path}/install.conf"
{
        show(
            "orchestrator_user",
            "deploy_user",
            "deploy_home",
            "docker",
            "docker_data_dir",
            "runner_memory",
            "install_claude",
            "extra_packages",
            "kit_commit",
        )
    }
"""
    values = parse(ok(script))

    assert values == {
        "orchestrator_user": ("orchi", "saved"),
        "deploy_user": ("dep", "saved"),
        "deploy_home": ("/srv/dep", "saved"),
        "docker": ("0", "saved"),
        "docker_data_dir": ("/data/docker", "saved"),
        "runner_memory": ("8G", "saved"),
        "install_claude": ("1", "saved"),
        "extra_packages": ("openjdk-21-jdk nodejs", "saved"),
        "kit_commit": (values["kit_commit"][0], "saved"),
    }
    assert values["kit_commit"][0] == "unknown" or len(values["kit_commit"][0]) >= 40


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("nonsense", "expected key=value"),
        ("colour=blue", "unknown key 'colour'"),
        ("orchestrator_user=Root!", "invalid orchestrator_user"),
        ("docker=yes", "invalid docker"),
        ("runner_memory=lots", "invalid runner_memory"),
        ("extra_packages=ok;rm", "invalid extra_packages"),
        ("project=relative/path", "invalid project"),
        ("kit_commit=$(id)", "invalid kit_commit"),
    ],
)
def test_install_conf_rejects_bad_lines(tmp_path: Path, line: str, message: str) -> None:
    conf = tmp_path / "install.conf"
    conf.write_text(f"deploy_user=deploy\n{line}\n", encoding="utf-8")

    result = bash(f'load_install_conf "{conf}"')

    assert result.returncode != 0
    assert f"{conf}:2: {message}" in result.stderr


def test_load_saved_options_reads_layout_and_conf(tmp_path: Path) -> None:
    (tmp_path / "layout.yaml").write_text(
        "# generated\nprefix: /srv/kit\nbin_dir: /usr/local/bin\netc_dir: /etc/agentkit\n"
        "state_dir: /srv/state\nrunner_root: /srv/runner\n",
        encoding="utf-8",
    )
    write_conf(tmp_path / "install.conf", orchestrator_user="orchi", runner_memory="50%", project="/p")

    values = parse(
        ok(
            f'load_saved_options "{tmp_path}"\n'
            + show("prefix", "state_dir", "orchestrator_user", "runner_memory", "docker")
        )
    )

    assert values["prefix"] == ("/srv/kit", "saved")
    assert values["state_dir"] == ("/srv/state", "saved")
    assert values["orchestrator_user"] == ("orchi", "saved")
    assert values["runner_memory"] == ("50%", "saved")
    assert values["docker"] == ("1", "default")


def test_load_saved_options_without_an_install_fails(tmp_path: Path) -> None:
    result = bash(f'load_saved_options "{tmp_path}"')

    assert result.returncode != 0
    assert "no earlier install found" in result.stderr


def test_command_line_overrides_saved_values(tmp_path: Path) -> None:
    write_conf(
        tmp_path / "install.conf",
        orchestrator_user="orchi",
        runner_memory="8G",
        docker="0",
        extra_packages="nodejs",
        project="/srv/proj",
        remote_url="/srv/origin.git",
    )
    script = f"""
load_saved_options "{tmp_path}"
snapshot_options
parse_args --runner-memory 50% --docker --extra-packages "openjdk-21-jdk" --orchestrator-user orchi
mark_overrides
{show("orchestrator_user", "runner_memory", "docker", "extra_packages", "project")}
"""
    values = parse(ok(script))

    assert values["orchestrator_user"] == ("orchi", "saved")
    assert values["runner_memory"] == ("50%", "override")
    assert values["docker"] == ("1", "override")
    assert values["extra_packages"] == ("openjdk-21-jdk", "override")
    assert values["project"] == ("/srv/proj", "saved")


def test_empty_extra_packages_clears_the_saved_list(tmp_path: Path) -> None:
    write_conf(tmp_path / "install.conf", extra_packages="nodejs maven")

    values = parse(
        ok(f'load_saved_options "{tmp_path}"\nparse_args --extra-packages ""\n' + show("extra_packages"))
    )

    assert values["extra_packages"][0] == ""


def test_no_install_claude_turns_the_saved_flag_off(tmp_path: Path) -> None:
    write_conf(tmp_path / "install.conf", install_claude="1")

    values = parse(
        ok(f'load_saved_options "{tmp_path}"\nparse_args --no-install-claude\n' + show("install_claude"))
    )

    assert values["install_claude"][0] == "0"


def test_etc_dir_is_found_before_parsing() -> None:
    assert ok("etc_dir_from_args --update --etc-dir /srv/etc/ --yes") == "/srv/etc"
    assert ok("etc_dir_from_args --update") == "/etc/agentkit"


def test_options_are_derived_from_an_older_install(tmp_path: Path) -> None:
    deploy = tmp_path / "deploy.yaml"
    deploy.write_text(
        "project_root: /home/orchi/projects/app\nremote_url: git@gitlab.com:me/app.git\nstate_dir: /var/lib/agentkit/app\n",
        encoding="utf-8",
    )
    sudoers = tmp_path / "sudoers"
    sudoers.write_text(
        "# agent-kit\n"
        'Defaults!/usr/local/bin/agentkit-runner-exec env_reset, !env_keep, secure_path="/usr/local/bin:/usr/bin:/bin"\n'
        "Defaults:orchi !setenv\n"
        "orchi ALL=(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *\n"
        "agentkit-runner ALL=(deployer) NOPASSWD: /usr/local/bin/agentkit-deploy check *, "
        "/usr/local/bin/agentkit-deploy run *\n",
        encoding="utf-8",
    )
    daemon = tmp_path / "daemon.json"
    daemon.write_text('{\n  "data-root": "/mnt/data/agentkit-docker"\n}\n', encoding="utf-8")
    slice_conf = tmp_path / "agentkit.conf"
    slice_conf.write_text("[Slice]\nMemoryMax=8G\n", encoding="utf-8")

    script = f'derive_install_options "{deploy}" "{sudoers}" "{daemon}" "{slice_conf}"\n' + show(
        "project", "remote_url", "orchestrator_user", "deploy_user", "docker_data_dir", "runner_memory", "docker"
    )
    values = parse(ok(script))

    assert values == {
        "project": ("/home/orchi/projects/app", "derived"),
        "remote_url": ("git@gitlab.com:me/app.git", "derived"),
        "orchestrator_user": ("orchi", "derived"),
        "deploy_user": ("deployer", "derived"),
        "docker_data_dir": ("/mnt/data/agentkit-docker", "derived"),
        "runner_memory": ("8G", "derived"),
        "docker": ("1", "default"),
    }


def test_derivation_skips_missing_files(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing")
    script = f'derive_install_options "{missing}" "{missing}" "{missing}" ""\n' + show(
        "orchestrator_user", "project"
    )

    values = parse(ok(script))

    assert values == {"orchestrator_user": ("orchestrator", "default"), "project": ("", "default")}


# --- project part: --update-files -------------------------------------------------------------------


def run_project(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(INSTALL_SH), *args], capture_output=True, text=True, check=False)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    if shutil.which("jq") is None or shutil.which("git") is None:
        pytest.skip("jq and git are needed for the project part")
    root = tmp_path / "proj"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    first = run_project(str(root))
    assert first.returncode == 0, first.stderr
    return root


def test_update_files_replaces_kit_files_and_keeps_the_users(project: Path) -> None:
    profile = project / ".agents" / "profile.yaml"
    profile.write_text("# my profile\n", encoding="utf-8")
    agent = project / ".claude" / "agents" / "developer.md"
    agent.write_text("old agent\n", encoding="utf-8")
    stale = project / ".claude" / "agents" / "retired.md"
    stale.write_text("gone from the kit\n", encoding="utf-8")
    settings = project / ".claude" / "settings.json"
    settings.write_text('{"model": "my-choice", "permissions": {"deny": ["Bash(mine *)"]}}\n', encoding="utf-8")

    result = run_project("--update-files", str(project))

    assert result.returncode == 0, result.stderr
    assert agent.read_text(encoding="utf-8") == (KIT_DIR / "agents" / "developer.md").read_text(encoding="utf-8")
    assert profile.read_text(encoding="utf-8") == "# my profile\n"
    assert stale.exists()
    assert ".claude/agents/retired.md is no longer shipped by the kit" in result.stderr
    merged = json.loads(settings.read_text(encoding="utf-8"))
    assert merged["model"] == "my-choice"
    assert "Bash(mine *)" in merged["permissions"]["deny"]
    assert "Bash(git tag *)" in merged["permissions"]["deny"]
    assert "Bash(agentctl *)" in merged["permissions"]["ask"]
    assert "Bash(agentkit-validate *)" in merged["permissions"]["allow"]
    assert "  update  .claude/agents/developer.md" in result.stdout
    assert "  keep    .agents/profile.yaml (yours)" in result.stdout
    assert re.search(r"^changed: [1-9]\d* files$", result.stdout, re.MULTILINE), result.stdout


def test_update_files_on_an_up_to_date_project_changes_nothing(project: Path) -> None:
    result = run_project("--update-files", str(project))

    assert result.returncode == 0, result.stderr
    assert "changed: 0 files" in result.stdout.splitlines()


def test_update_files_adds_a_missing_user_file(project: Path) -> None:
    (project / "design" / "README.md").unlink()

    result = run_project("--update-files", str(project))

    assert (project / "design" / "README.md").exists()
    assert "changed: 1 files" in result.stdout.splitlines()


def test_update_files_and_force_exclude_each_other(project: Path) -> None:
    result = run_project("--update-files", "--force", str(project))

    assert result.returncode != 0
    assert "--force and --update-files exclude each other" in result.stderr


# --- backup --------------------------------------------------------------------------------------------


def test_backup_copies_state_and_kit_files(project: Path, tmp_path: Path) -> None:
    state = project / ".agents" / "state"
    con = sqlite3.connect(state / "pipeline.db")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS backup_probe (v TEXT)")
    con.execute("INSERT INTO backup_probe VALUES ('kept')")
    con.commit()  # stays open: the change may still be in the WAL file
    (state / "usage.json").write_text("{}\n", encoding="utf-8")
    etc = tmp_path / "etc"
    etc.mkdir()
    write_conf(etc / "install.conf", kit_commit="a" * 40)
    root = tmp_path / "backups"

    out = ok(f"""
ORCH_USER="$(id -un)" CONFIG_DIR="{etc}"
load_install_conf "{etc}/install.conf"
create_backup "{project}" "{root}" {"b" * 40}
printf 'dir=%s\\n' "${{BACKUP_DIR[proj]}}"
""")
    con.close()

    backup = Path(out.split("dir=")[1].strip())
    assert backup.parent == root
    assert backup.name.startswith("proj-")
    assert oct(root.stat().st_mode & 0o777) == "0o700"
    assert oct(backup.stat().st_mode & 0o777) == "0o700"
    copied = sqlite3.connect(backup / "state" / "pipeline.db")
    assert copied.execute("SELECT v FROM backup_probe").fetchall() == [("kept",)]
    copied.close()
    assert not (backup / "state" / "pipeline.db-wal").exists()
    assert (backup / "state" / "usage.json").read_text(encoding="utf-8") == "{}\n"
    with tarfile.open(backup / "project-files.tar.gz") as tar:
        names = tar.getnames()
    assert ".claude/agents/developer.md" in names
    assert ".claude/settings.json" in names
    assert any(name.startswith(".agents/kit/") for name in names)
    assert not any(name.startswith(".agents/profile") for name in names)
    assert (backup / "install.conf").read_text(encoding="utf-8") == (etc / "install.conf").read_text(
        encoding="utf-8"
    )
    kit = (backup / "kit.txt").read_text(encoding="utf-8")
    assert f"old_kit_commit={'a' * 40}" in kit
    assert f"new_kit_commit={'b' * 40}" in kit
    assert f"project={project}" in kit


# --- install.sh --update ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("was_paused", "validate_ok", "changes", "expected"),
    [
        (0, 1, 0, []),
        (1, 1, 0, ["it was paused before the update"]),
        (0, 0, 0, ["agentkit-validate failed"]),
        (0, 1, 3, ["3 project files changed: the runner only sees them once they are pushed"]),
        (1, 0, 2, ["it was paused before the update", "agentkit-validate failed", "2 project files changed"]),
    ],
)
def test_pause_reasons(was_paused: int, validate_ok: int, changes: int, expected: list[str]) -> None:
    lines = ok(f"pause_reasons {was_paused} {validate_ok} {changes}").splitlines()

    assert len(lines) == len(expected)
    assert all(line.startswith(want) for line, want in zip(lines, expected, strict=True))


@pytest.mark.parametrize(("text", "seconds"), [("90", "90"), ("90s", "90"), ("30m", "1800"), ("2h", "7200")])
def test_parse_duration(text: str, seconds: str) -> None:
    assert ok(f"parse_duration {text}") == seconds


@pytest.mark.parametrize("text", ["", "1d", "-5", "5 m", "m"])
def test_parse_duration_rejects(text: str) -> None:
    assert bash(f'parse_duration "{text}"').returncode != 0


def test_update_needs_root() -> None:
    result = run_project("--update", "--dry-run")

    assert result.returncode != 0
    assert "--update must run as root" in result.stderr


def test_pause_and_resume_leave_a_pause_by_someone_else_alone(project: Path) -> None:
    paused = project / ".agents" / "state" / "paused"
    out = ok(f"""
ORCH_USER="$(id -un)" PROJECT="{project}"
pause_pipeline
printf 'paused_by_update=%s was_paused=%s\\n' "${{PAUSED_BY_UPDATE[proj]}}" "${{WAS_PAUSED[proj]}}"
cat "{paused}"
resume_pipeline
""")
    assert "paused_by_update=1 was_paused=0" in out
    assert "paused by install.sh --update" in out
    assert not paused.exists()

    paused.write_text("paused by agentctl\n", encoding="utf-8")
    out = ok(f"""
ORCH_USER="$(id -un)" PROJECT="{project}"
pause_pipeline
printf 'paused_by_update=%s was_paused=%s\\n' "${{PAUSED_BY_UPDATE[proj]}}" "${{WAS_PAUSED[proj]}}"
resume_pipeline
""")
    assert "paused_by_update=0 was_paused=1" in out
    assert paused.read_text(encoding="utf-8") == "paused by agentctl\n"


def test_an_earlier_failed_update_pause_is_taken_over(project: Path) -> None:
    paused = project / ".agents" / "state" / "paused"
    paused.write_text("paused by install.sh --update\n", encoding="utf-8")

    out = ok(f"""
ORCH_USER="$(id -un)" PROJECT="{project}"
pause_pipeline
printf 'paused_by_update=%s was_paused=%s\\n' "${{PAUSED_BY_UPDATE[proj]}}" "${{WAS_PAUSED[proj]}}"
""")

    assert "paused_by_update=1 was_paused=0" in out


def test_wait_for_pipeline_gives_up_on_a_busy_lock(project: Path) -> None:
    lock = project / ".agents" / "state" / "lock"
    lock.touch()
    with lock.open("rb") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = bash(f'ORCH_USER="$(id -un)" PROJECT="{project}" WAIT_SECONDS=1\nwait_for_pipeline')

    assert result.returncode != 0
    assert "waiting up to 1s" in result.stdout
    assert "the pipeline is still busy after 1s" in result.stderr


def test_wait_for_pipeline_takes_every_lock(project: Path) -> None:
    out = ok(f'ORCH_USER="$(id -un)" PROJECT="{project}" WAIT_SECONDS=1\nwait_for_pipeline')

    assert "pipeline: proj: idle" in out
    for name in ("lock", "orchestrator.lock", "release.lock"):
        assert (project / ".agents" / "state" / name).exists()


def test_update_plan_lists_options_with_their_source(tmp_path: Path) -> None:
    write_conf(tmp_path / "install.conf", orchestrator_user="orchi", runner_memory="8G", kit_commit="unknown")
    out = ok(f"""
user_home() {{ printf '/home/%s' "$1"; }}
load_saved_options "{tmp_path}"
snapshot_options
parse_args --runner-memory 50%
finalize_layout
mark_overrides
PROJECT=/home/orchi/projects/app REMOTE_URL=/srv/app.git
register_project
NEW_KIT_COMMIT={"c" * 40}
print_update_plan
""")

    assert "version:  unknown -> cccccccccccc" in out
    assert re.search(r"orchestrator_user\s+orchi\s+\(saved\)", out)
    assert re.search(r"runner_memory\s+50%\s+\(override\)", out)
    assert re.search(r"docker\s+1\s+\(default\)", out)
    assert re.search(r"docker_data_dir\s+<none>\s+\(default\)", out)
    assert re.search(r"backup\s+/home/orchi/agentkit-backups/app-<UTC time>/", out)


def test_update_plan_warns_about_derived_values(tmp_path: Path) -> None:
    (tmp_path / "deploy.yaml").write_text("project_root: /srv/app\nremote_url: /srv/app.git\n", encoding="utf-8")
    result = bash(f"""
user_home() {{ printf '/home/%s' "$1"; }}
load_saved_options "{tmp_path}"
load_projects
finalize_layout
print_update_plan
""")

    assert result.returncode == 0, result.stderr
    assert re.search(r"project\s+/srv/app\s+\(saved\)", result.stdout)
    assert "the values marked 'derived' were read from the earlier install" in result.stderr


def test_failed_update_explains_the_state() -> None:
    result = bash("""
PROJECT=/srv/app ORCH_USER=orchi
register_project
PAUSED_BY_UPDATE[app]=1 BACKUP_DIR[app]=/home/orchi/agentkit-backups/app-x
SAVED_KIT_COMMIT=0123456789abcdef0123456789abcdef01234567 UPDATE_STAGE="system part"
trap update_exit EXIT
false
""")

    assert result.returncode != 0
    assert "the update stopped during: system part" in result.stderr
    assert "The pipeline stays paused" in result.stderr
    assert "check out the old kit commit (0123456789ab)" in result.stderr


def test_backup_bundles_a_local_admin_hub(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is needed")
    hub = tmp_path / "admin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(hub)], check=True)
    checkout = tmp_path / "admin"
    subprocess.run(["git", "clone", "-q", str(hub), str(checkout)], check=True, capture_output=True)
    env = "GIT_AUTHOR_NAME=a GIT_AUTHOR_EMAIL=a@b GIT_COMMITTER_NAME=a GIT_COMMITTER_EMAIL=a@b"
    subprocess.run(
        [
            "bash",
            "-c",
            f"cd {checkout} && echo x > f && git add f && {env} git commit -qm x && git push -q origin HEAD",
        ],
        check=True,
        capture_output=True,
    )

    ok(f'ORCH_USER="$(id -un)"\nbackup_admin_hub "{checkout}" "{tmp_path}/hub.bundle"')

    listing = subprocess.run(
        ["git", "bundle", "list-heads", str(tmp_path / "hub.bundle")], capture_output=True, text=True, check=False
    )
    assert listing.returncode == 0 and "refs/heads/" in listing.stdout


def test_backup_skips_a_project_with_a_network_remote(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git is needed")
    checkout = tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(
        ["git", "-C", str(checkout), "remote", "add", "origin", "git@example.com:me/app.git"], check=True
    )

    ok(f'ORCH_USER="$(id -un)"\nbackup_admin_hub "{checkout}" "{tmp_path}/hub.bundle"')

    assert not (tmp_path / "hub.bundle").exists()


def test_admin_remote_url_round_trips_and_is_derived(tmp_path: Path) -> None:
    conf = tmp_path / "install.conf"
    deploy = tmp_path / "deploy.yaml"
    deploy.write_text(
        "project_root: /home/orchi/projects/app-admin\nremote_url: git@gitlab.com:me/app.git\n"
        "state_dir: /var/lib/agentkit/app-admin\nadmin_remote_url: /home/orchi/projects/app-admin.git\n",
        encoding="utf-8",
    )

    saved = parse(
        ok(
            f'ADMIN_REMOTE_URL=git@gitlab.com:me/admin.git\nproject_conf_text >"{conf}"\nADMIN_REMOTE_URL=""\n'
            f'load_install_conf "{conf}"\n' + show("admin_remote_url")
        )
    )
    derived = parse(
        ok(
            f'derive_install_options "{deploy}" /nonexistent /nonexistent /nonexistent\n'
            + show("admin_remote_url")
        )
    )

    assert saved == {"admin_remote_url": ("git@gitlab.com:me/admin.git", "saved")}
    assert derived == {"admin_remote_url": ("/home/orchi/projects/app-admin.git", "derived")}


def test_admin_remote_url_is_validated(tmp_path: Path) -> None:
    conf = tmp_path / "install.conf"
    write_conf(conf, admin_remote_url="--upload-pack=evil")

    result = bash(f'load_install_conf "{conf}"')

    assert result.returncode != 0
