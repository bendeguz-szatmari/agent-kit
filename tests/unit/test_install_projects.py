"""Several projects per install (scripts/projects.sh): registry, migration, deploy rule, update of all of them."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

INSTALL_SH = Path(__file__).resolve().parents[2] / "install.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")

LIST = """
for name in $(project_names); do
  select_project "$name"
  printf '%s=%s|%s|%s|%s\\n' "$name" "$PROJECT" "$REMOTE_URL" "$ADMIN_REMOTE_URL" "$DEPLOY"
done
"""


def bash(script: str) -> subprocess.CompletedProcess[str]:
    full = f'source "{INSTALL_SH}"\n{script}'
    return subprocess.run(["bash", "-c", full], capture_output=True, text=True, check=False)


def ok(script: str) -> str:
    result = bash(script)
    assert result.returncode == 0, result.stderr
    return result.stdout


def conf(etc: Path, name: str, root: str, deploy: int = 1) -> None:
    (etc / "projects").mkdir(exist_ok=True)
    (etc / "projects" / f"{name}.conf").write_text(
        f"project={root}\nremote_url=/srv/{name}.git\nadmin_remote_url=\ndeploy={deploy}\n", encoding="utf-8"
    )


def test_registry_round_trip_keeps_the_current_options(tmp_path: Path) -> None:
    out = ok(f"""
CONFIG_DIR="{tmp_path}"
PROJECT="/srv/one" REMOTE_URL=/srv/one.git ADMIN_REMOTE_URL=/srv/one-admin.git DEPLOY=1
register_project
PROJECT="/srv/two" REMOTE_URL="" ADMIN_REMOTE_URL="" DEPLOY=0
register_project
write_project_confs >/dev/null
printf 'current=%s %s\\n' "$PROJECT" "$DEPLOY"
PROJECT_PATHS=() PROJECT_REMOTES=() PROJECT_ADMIN_REMOTES=() PROJECT_DEPLOYS=()
load_projects
{LIST}""")

    assert out.splitlines() == [
        "current=/srv/two 0",
        "one=/srv/one|/srv/one.git|/srv/one-admin.git|1",
        "two=/srv/two|||0",
    ]


@pytest.mark.parametrize("path", ["/srv/exchange", "/srv/my app", "/srv/.hidden", "/srv/-x"])
def test_unusable_project_names_are_refused(path: str) -> None:
    result = bash(f'PROJECT="{path}"\nregister_project')

    assert result.returncode != 0
    assert "invalid project name" in result.stderr


def test_two_projects_cannot_share_a_name() -> None:
    result = bash("PROJECT=/srv/a/app\nregister_project\nPROJECT=/srv/b/app\nregister_project")

    assert result.returncode != 0
    assert "a project named app is already registered (/srv/a/app)" in result.stderr


def test_a_conf_that_names_another_project_is_refused(tmp_path: Path) -> None:
    conf(tmp_path, "one", "/srv/two")

    result = bash(f'CONFIG_DIR="{tmp_path}"\nload_projects')

    assert result.returncode != 0
    assert "its project must be a path ending in /one" in result.stderr


LEGACY_DEPLOY = (
    "project_root: /srv/app\nremote_url: /srv/app.git\nstate_dir: /var/lib/agentkit/app\n"
    "token_file: /home/deploy/.token\n"
)


@pytest.mark.parametrize("with_install_conf", [True, False])
def test_an_older_single_project_install_is_migrated(tmp_path: Path, with_install_conf: bool) -> None:
    if with_install_conf:
        (tmp_path / "install.conf").write_text(
            "orchestrator_user=orchi\nproject=/srv/app\nremote_url=/srv/app.git\ndeploy=1\n", encoding="utf-8"
        )
    (tmp_path / "deploy.yaml").write_text(LEGACY_DEPLOY, encoding="utf-8")

    ok(
        f'CONFIG_DIR="{tmp_path}"\nload_saved_options "{tmp_path}"\nload_projects\n'
        "write_project_confs\nmigrate_deploy_config\nmigrate_deploy_config"
    )

    assert (tmp_path / "deploy.d" / "app.yaml").read_text(encoding="utf-8") == LEGACY_DEPLOY
    assert not (tmp_path / "deploy.yaml").exists()
    assert (tmp_path / "deploy.yaml.migrated").exists()
    lines = (tmp_path / "projects" / "app.conf").read_text(encoding="utf-8").splitlines()
    assert {"project=/srv/app", "remote_url=/srv/app.git", "deploy=1"} <= set(lines)


@pytest.mark.parametrize("saved", ["project=/srv/app\ndeploy=0\n", "project=/srv/new\ndeploy=1\n"])
def test_a_leftover_deploy_config_is_not_activated(tmp_path: Path, saved: str) -> None:
    (tmp_path / "install.conf").write_text(saved, encoding="utf-8")
    (tmp_path / "deploy.yaml").write_text(LEGACY_DEPLOY, encoding="utf-8")

    ok(f'CONFIG_DIR="{tmp_path}"\nload_projects\nmigrate_deploy_config')

    assert not (tmp_path / "deploy.d" / "app.yaml").exists()
    assert (tmp_path / "deploy.d" / "app.yaml.disabled").exists()


def test_install_conf_no_longer_holds_a_project() -> None:
    text = ok("PROJECT=/srv/app REMOTE_URL=/srv/app.git\ninstall_conf_text")

    assert "/srv/app" not in text
    assert "orchestrator_user=orchestrator" in text.splitlines()


@pytest.mark.parametrize(("deploys", "rule"), [((1, 0), True), ((0, 1), True), ((0, 0), False)])
def test_the_deploy_rule_stays_while_any_project_deploys(
    tmp_path: Path, deploys: tuple[int, int], rule: bool
) -> None:
    conf(tmp_path, "one", "/srv/one", deploys[0])
    conf(tmp_path, "two", "/srv/two", deploys[1])

    text = ok(f'CONFIG_DIR="{tmp_path}"\nDEPLOY=1\nload_projects\nfinalize_layout\nsudoers_text')

    assert ("agentkit-deploy check *" in text) is rule


def test_turning_deploy_off_disables_only_that_projects_config(tmp_path: Path) -> None:
    (tmp_path / "deploy.d").mkdir()
    for name in ("one", "two"):
        (tmp_path / "deploy.d" / f"{name}.yaml").write_text("token_file: /t\n", encoding="utf-8")

    out = ok(
        f'CONFIG_DIR="{tmp_path}"\ndisable_deploy_config one >/dev/null\n'
        'existing_token_line "$(deploy_config_file one)"'
    )

    assert sorted(p.name for p in (tmp_path / "deploy.d").iterdir()) == ["one.yaml.disabled", "two.yaml"]
    assert out == "token_file: /t\n"


def overrides(etc: Path, args: str) -> str:
    """What --update makes of the saved projects and its command line."""
    return f"""
CONFIG_DIR="{etc}"
load_projects
clear_project
DEPLOY=""
parse_args --update {args}
apply_project_overrides
{LIST}"""


def test_update_options_change_only_the_named_project(tmp_path: Path) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    conf(tmp_path, "one", str(one))
    conf(tmp_path, "two", str(two))

    out = ok(overrides(tmp_path, f"--project {two} --no-deploy"))
    ambiguous = bash(overrides(tmp_path, "--no-deploy"))
    unknown = bash(overrides(tmp_path, f"--project {tmp_path}"))

    assert out.splitlines() == [f"one={one}|/srv/one.git||1", f"two={two}|/srv/two.git||0"]
    assert ok(overrides(tmp_path, "")).splitlines()[1] == f"two={two}|/srv/two.git||1"
    assert ambiguous.returncode != 0 and "need --project <path>" in ambiguous.stderr
    assert unknown.returncode != 0 and "add it with install.sh --add-project" in unknown.stderr


def test_update_options_go_to_the_only_project(tmp_path: Path) -> None:
    conf(tmp_path, "one", "/srv/one")

    out = ok(overrides(tmp_path, "--remote-url /srv/new.git"))

    assert out == "one=/srv/one|/srv/new.git||1\n"


UPDATE_BOTH = """
ORCH_USER="$(id -un)" WAIT_SECONDS=1 NEW_KIT_COMMIT=unknown
for PROJECT in "{one}" "{two}"; do register_project; done
as_orchestrator() {{ "$@"; }}
validate_after_update() {{ VALIDATE_OK[$(current_project_name)]=1; }}
update_project_files() {{ {files} }}
for_each_project pause_pipeline
for_each_project wait_for_pipeline
for_each_project backup_current_project "{backups}"
ls "{one}/.agents/state/paused" "{two}/.agents/state/paused"
for_each_project update_current_project
printf 'failed=%s\\n' "${{!UPDATE_FAILED[*]}}"
"""


@pytest.mark.parametrize(
    ("files", "paused", "failed"),
    [
        ("PROJECT_CHANGES[$(current_project_name)]=0;", [], ""),
        ('[[ "$PROJECT" == */two ]] && PROJECT_CHANGES[two]=0 || PROJECT_CHANGES[one]=3;', ["one"], ""),
        ('[[ "$PROJECT" == */two ]] && PROJECT_CHANGES[two]=0;', ["one"], "one"),
    ],
)
def test_a_project_that_needs_attention_does_not_hold_back_the_other(
    tmp_path: Path, files: str, paused: list[str], failed: str
) -> None:
    roots = {name: tmp_path / name for name in ("one", "two")}
    for root in roots.values():
        root.mkdir()

    out = ok(UPDATE_BOTH.format(**roots, files=files, backups=tmp_path / "backups"))

    assert [n for n, root in roots.items() if (root / ".agents" / "state" / "paused").exists()] == paused
    assert f"failed={failed}\n" in out
    assert len(list((tmp_path / "backups").iterdir())) == 2


def test_add_project_needs_the_installed_kit_and_no_machine_options(tmp_path: Path) -> None:
    (tmp_path / "install.conf").write_text(f"kit_commit={'a' * 40}\n", encoding="utf-8")
    prepare = f'load_saved_options "{tmp_path}"\nsnapshot_options\n'

    other_kit = bash(prepare + f'parse_args --add-project "{tmp_path}"\nmark_overrides\nadd_project')
    machine = bash(
        prepare + f'parse_args --add-project "{tmp_path}" --runner-memory 1G\nmark_overrides\n'
        'SAVED_KIT_COMMIT="$(current_kit_commit)"\nadd_project'
    )

    assert other_kit.returncode != 0 and "is not the installed version (aaaaaaaaaaaa)" in other_kit.stderr
    assert machine.returncode != 0 and "runner_memory is an option of the whole install" in machine.stderr


@pytest.mark.parametrize("args", ["--add-project /tmp", "--remove-project app"])
def test_add_and_remove_need_root(args: str) -> None:
    result = subprocess.run(["bash", str(INSTALL_SH), *args.split()], capture_output=True, text=True, check=False)

    assert result.returncode != 0
    assert "must run as root" in result.stderr
