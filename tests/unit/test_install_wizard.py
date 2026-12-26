"""Interactive install and upgrade (scripts/wizard.sh): prompts, steps, kit pull and publishing (no root needed)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

KIT_DIR = Path(__file__).resolve().parents[2]
INSTALL_SH = KIT_DIR / "install.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None, reason="bash and git are needed"
)


def bash(script: str, answers: str = "") -> subprocess.CompletedProcess[str]:
    """Run `script` with install.sh's functions defined, `answers` on stdin."""
    full = f'source "{INSTALL_SH}"\n{script}'
    return subprocess.run(["bash", "-c", full], input=answers, capture_output=True, text=True, check=False)


def ok(script: str, answers: str = "") -> str:
    result = bash(script, answers)
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    return result.stdout


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, text: str = "x\n") -> None:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", f"change {name}")


@pytest.fixture
def clones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Two clones of one bare origin, both at its first commit: (the one under test, someone else's)."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Alice")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "alice@example.com")
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    git(tmp_path, "clone", "-q", "origin.git", "other")
    git(tmp_path / "other", "checkout", "-q", "-B", "main")
    commit(tmp_path / "other", ".gitignore", ".agents/state/\n")
    git(tmp_path / "other", "push", "-q", "-u", "origin", "main")
    git(tmp_path, "clone", "-q", "origin.git", "mine")
    git(tmp_path / "mine", "config", "user.name", "Alice")
    git(tmp_path / "mine", "config", "user.email", "alice@example.com")
    return tmp_path / "mine", tmp_path / "other"


# --- prompts ---------------------------------------------------------------------------------------


def test_enter_takes_the_default() -> None:
    assert ok('ask_value User orchestrator valid_user_name "a name" >/dev/null; echo "$ANSWER"', "\n") == (
        "orchestrator\n"
    )


def test_an_invalid_value_is_explained_and_asked_again() -> None:
    out = ok('ask_value User "" valid_user_name "a lower-case name"; echo "got $ANSWER"', "Root!\n  dev  \n")

    assert "Not valid: 'Root!'. Expected: a lower-case name." in out
    assert out.endswith("got dev\n")


def test_none_clears_an_optional_value() -> None:
    out = ok('ask_value Dir /data valid_layout_path "a path" optional; echo "got <$ANSWER>"', "none\n")

    assert out.endswith("got <>\n")


def test_end_of_input_aborts_without_changes() -> None:
    result = bash('ask_value User orchestrator valid_user_name "a name"; echo reached')

    assert result.returncode != 0
    assert "aborted; nothing was changed" in result.stderr
    assert "reached" not in result.stdout


@pytest.mark.parametrize(
    ("answers", "default", "expected"),
    [("\n", 1, "yes"), ("\n", 0, "no"), ("Yes\n", 0, "yes"), ("what\nn\n", 1, "no")],
)
def test_yes_no(answers: str, default: int, expected: str) -> None:
    out = ok(f'if ask_yes_no "Sure?" {default}; then echo "=yes"; else echo "=no"; fi', answers)

    assert out.endswith(f"={expected}\n")


@pytest.mark.parametrize("url", ["https://me:token@example.com/a.git", "https://token@example.com/a.git"])
def test_urls_with_credentials_are_refused(url: str) -> None:
    assert bash(f'valid_public_url "{url}"').returncode != 0


@pytest.mark.parametrize(
    ("url", "ssh"),
    [
        ("git@example.com:me/app.git", True),
        ("ssh://git@example.com/me/app.git", True),
        ("https://example.com/me/app.git", False),
        ("/srv/origin.git", False),
    ],
)
def test_accepted_urls_and_ssh_detection(url: str, ssh: bool) -> None:
    ok(f'valid_public_url "{url}"')
    assert (bash(f'is_ssh_url "{url}"').returncode == 0) is ssh
    assert ok(f'repo_name "{url}"') in {"app", "origin"}


# --- start -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "wanted"),
    [("", True), ("--etc-dir /x", True), ("--system", False), ("/srv/app", False), ("--update --yes", False)],
)
def test_only_a_bare_call_is_interactive(args: str, wanted: bool) -> None:
    result = bash(f"on_terminal() {{ return 0; }}\nwizard_requested {args}")

    assert (result.returncode == 0) is wanted


def test_bare_call_without_a_terminal_still_prints_the_usage() -> None:
    result = subprocess.run(
        ["bash", str(INSTALL_SH)], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )

    assert result.returncode != 0
    assert "Usage:" in result.stderr
    assert "project path missing" in result.stderr


# --- steps -----------------------------------------------------------------------------------------


def test_every_step_is_used_and_explained() -> None:
    out = ok('for k in "${STEP_ORDER[@]}"; do echo "$k|${STEP_TITLE[$k]}|${STEP_TEXT[$k]}"; done')
    source = INSTALL_SH.read_text(encoding="utf-8")
    source += (KIT_DIR / "scripts" / "update.sh").read_text(encoding="utf-8")
    source += (KIT_DIR / "scripts" / "wizard.sh").read_text(encoding="utf-8")

    for line in out.splitlines():
        key, title, text = line.split("|")
        assert title and text
        assert f"  step {key}\n" in source


@pytest.mark.parametrize(
    ("options", "missing"),
    [
        ("DEPLOY=1 RUNNER_DOCKER=1 INSTALL_CLAUDE=1 PROJECT=/p PROJECT_SOURCE=clone", set()),
        ("DEPLOY=0 RUNNER_DOCKER=1 INSTALL_CLAUDE=1 PROJECT=/p PROJECT_SOURCE=clone", {"deploy"}),
        ("DEPLOY=1 RUNNER_DOCKER=0 INSTALL_CLAUDE=0 PROJECT=/p PROJECT_SOURCE=clone", {"docker", "claude"}),
        (
            "DEPLOY=1 RUNNER_DOCKER=1 INSTALL_CLAUDE=1 PROJECT= PROJECT_SOURCE=none",
            {"project", "permissions"},
        ),
    ],
)
def test_steps_that_do_not_apply_are_not_counted(options: str, missing: set[str]) -> None:
    out = ok(f'INTERACTIVE=1 {options}\nplan_steps\necho "${{ACTIVE_STEPS[*]}}"\nstep save')
    steps = out.splitlines()[0].split()

    everything = {
        "dependencies", "orchestrator", "program", "project", "deploy", "runner", "claude", "docker",
        "exchange", "sudo", "permissions", "save",
    }  # fmt: skip
    assert set(steps) == everything - missing
    assert f"[{len(steps)}/{len(steps)}] Save the options" in out


def test_flag_based_commands_print_no_step_headers() -> None:
    assert ok("plan_steps\nstep dependencies") == ""


# --- install questions -----------------------------------------------------------------------------

QUESTIONS = """
user_home() { printf '/home/%s' "$1"; }
docker_problem() { :; }
add_ssh_client() { :; }
SAFE_PATH=/usr/bin
"""


def test_defaults_install_a_clone_with_deploy() -> None:
    url = "git@example.com:me/app.git"
    # user, clone, URL, in the project, directory, deploy, user, URL, docker, dir, memory, claude, packages, layout
    answers = f"\n\n{url}\n" + "\n" * 11
    script = f"""{QUESTIONS}
CONFIG_DIR=/nonexistent
wizard_install >/dev/null
finalize_layout
echo "$SYSTEM $PROJECT_SOURCE $PROJECT $REMOTE_URL $DEPLOY $RUNNER_DOCKER $INSTALL_CLAUDE"
"""

    assert ok(script, answers) == (f"1 clone /home/orchestrator/projects/app {url} 1 1 1\n")


def test_admin_repo_without_deploy() -> None:
    url = "https://example.com/me/app.git"
    answers = "\n".join(
        ["orchi", "1", url, "2", "", "Alice", "a@example.com", "", "n", "n", "n", "nodejs npm", ""]
    )
    script = f"""{QUESTIONS}
CONFIG_DIR=/nonexistent
wizard_install >/dev/null
project_part_args
echo "$DEPLOY $RUNNER_DOCKER $INSTALL_CLAUDE ${{EXTRA_PACKAGES[*]}} | ${{PROJECT_ARGS[*]}}"
"""

    assert ok(script, answers + "\n") == (
        f"0 0 0 nodejs npm | --admin-repo --code-url {url} /home/orchi/projects/app-admin\n"
    )


# Two registered projects; only the first deploys.
TWO_PROJECTS = """
CONFIG_DIR=/nonexistent
PROJECT=/srv/one REMOTE_URL=/srv/one.git DEPLOY=1 DEPLOY_USER=shipper
register_project
PROJECT=/srv/two REMOTE_URL="" DEPLOY=0
register_project
clear_project
"""


def test_another_project_is_added_with_its_own_options() -> None:
    url = "https://example.com/me/three.git"
    # user, clone, URL, in the project, a taken name, the default, no deploy, docker, dir, memory, claude, packages, layout
    answers = f"\n1\n{url}\n\n/elsewhere/two\n\nn" + "\n" * 7
    script = f"""{QUESTIONS}{TWO_PROJECTS}
wizard_install
register_project
plan_steps
echo "=$PROJECT <$REMOTE_URL> $DEPLOY $(deploy_needed && echo deploy_user) $(project_list)"
"""

    out = ok(script, answers)

    assert "Already set up: one two" in out
    assert "Not valid: '/elsewhere/two'" in out
    assert out.endswith("=/home/orchestrator/projects/three <> 0 deploy_user one three two \n")


def test_a_second_deploying_project_shares_the_deploy_user() -> None:
    url = "https://example.com/me/three.git"
    answers = f"\n1\n{url}\n\n\ny" + "\n" * 9
    script = f'{QUESTIONS}{TWO_PROJECTS}\nwizard_install\necho "=$DEPLOY_USER $REMOTE_URL"'

    out = ok(script, answers)

    assert "Deploy user (created if missing)" not in out
    assert out.endswith(f"=shipper {url}\n")


def test_choosing_a_registered_checkout_offers_its_saved_options(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    script = f"""{QUESTIONS}
CONFIG_DIR=/nonexistent PROJECT="{app}" REMOTE_URL=git@example.com:me/app.git DEPLOY=1
register_project
clear_project
wizard_install >/dev/null
echo "$PROJECT_SOURCE $PROJECT $REMOTE_URL $DEPLOY"
"""

    assert ok(script, "\n" * 12) == f"existing {app} git@example.com:me/app.git 1\n"


def test_equivalent_command_parses_back_to_the_same_options() -> None:
    settings = """
ORCH_USER=orchi DEPLOY_USER=dep PROJECT="/home/orchi/my app" REMOTE_URL=git@example.com:me/app.git
RUNNER_MEMORY=8G DOCKER_DATA_DIR=/data/docker INSTALL_CLAUDE=1 EXTRA_PACKAGES=(openjdk-21-jdk maven)
STATE_ROOT=/srv/state
"""
    show = 'for k in "${SHOWN_OPTIONS[@]}" "${PROJECT_CONF_KEYS[@]}"; do echo "$k=$(option_value "$k")"; done'
    command = ok(f"{settings}\nequivalent_command")
    assert command.startswith(f"{KIT_DIR}/install.sh --system --yes ")

    parsed = ok(f'set -- {command}\nshift\nparse_args "$@"\n{show}')

    assert parsed == ok(f"{settings}\n{show}")


def test_failed_clone_can_be_skipped(tmp_path: Path) -> None:
    result = bash(
        f"""
ORCH_USER="$(id -un)" INTERACTIVE=1 PROJECT_SOURCE=clone
CLONE_URL="{tmp_path}/missing.git" PROJECT="{tmp_path}/projects/app" CONFIG_DIR="{tmp_path}/etc"
register_project
plan_steps
fetch_project
echo "project=<$PROJECT> registered=<$(project_names)>"
""",
        "1\n4\n",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.count("The project is not ready.") == 2
    assert result.stdout.endswith("project=<> registered=<>\n")
    assert "the project was skipped" in result.stderr


# --- upgrade: options ------------------------------------------------------------------------------


def test_review_changes_one_option_and_refuses_bad_values() -> None:
    out = ok(
        """
PROJECT=/srv/app REMOTE_URL=git@example.com:me/app.git
register_project
snapshot_options
review_options
mark_overrides
select_project app
echo "$RUNNER_MEMORY ${OPTION_SOURCE[runner_memory]} $RUNNER_DOCKER $REMOTE_URL"
""",
        "99\n6\nlots\n8G\n4\nno\n10\nhttps://token@example.com/a.git\n\n\n",
    )

    assert "enter a number from 1 to 12" in out
    assert "Not valid for runner_memory: 'lots'" in out
    assert "the URL holds a user name or token" in out
    assert out.endswith("8G override 0 git@example.com:me/app.git\n")


def test_review_changes_one_project_and_the_update_keeps_the_others() -> None:
    out = ok(
        f"""{TWO_PROJECTS}
snapshot_options
review_options
clear_project
DEPLOY=""
apply_project_overrides
for name in $(project_names); do
  select_project "$name"
  echo "=$name $REMOTE_URL $DEPLOY ${{OPTION_SOURCE[$name/deploy]:-saved}}"
done
""",
        "15\nyes\n13\n/srv/two.git\n\n",
    )

    assert "Project one (/srv/one)" in out
    assert "15) deploy             1 (changed)" in out
    assert out.endswith("=one /srv/one.git 1 saved\n=two /srv/two.git 1 override\n")


# --- upgrade: pulling the kit ----------------------------------------------------------------------


def pull(kit: Path, answers: str = "") -> subprocess.CompletedProcess[str]:
    # KIT_DIR is readonly once install.sh is sourced: source a copy of the scripts from the checkout's side.
    script = f"""
source <(sed 's|^KIT_DIR=.*|KIT_DIR="{KIT_DIR}"|; s|^readonly KIT_DIR$||' "{INSTALL_SH}")
KIT_DIR="{kit}" KIT_PULLED=0
pull_kit
echo "pulled=$KIT_PULLED"
"""
    return subprocess.run(["bash", "-c", script], input=answers, capture_output=True, text=True, check=False)


def test_pull_gets_new_commits(clones: tuple[Path, Path]) -> None:
    mine, other = clones
    commit(other, "new.txt")
    git(other, "push", "-q")

    declined = pull(mine, "n\n")
    assert declined.returncode == 0, declined.stderr
    assert "pulled=0" in declined.stdout
    assert not (mine / "new.txt").exists()

    result = pull(mine, "\n")
    assert result.returncode == 0, result.stderr
    assert "1 new commits in origin/main" in result.stdout
    assert "change new.txt" in result.stdout
    assert "pulled=1" in result.stdout
    assert (mine / "new.txt").exists()


def test_pull_when_up_to_date_asks_nothing(clones: tuple[Path, Path]) -> None:
    result = pull(clones[0])

    assert result.returncode == 0, result.stderr
    assert "main has everything from origin/main" in result.stdout


def test_pull_stops_on_uncommitted_changes(clones: tuple[Path, Path]) -> None:
    (clones[0] / "draft.txt").write_text("x", encoding="utf-8")

    result = pull(clones[0])

    assert result.returncode != 0
    assert "has uncommitted changes" in result.stderr


def test_pull_leaves_a_fixed_commit_and_a_diverged_branch_alone(clones: tuple[Path, Path]) -> None:
    mine, other = clones
    commit(other, "theirs.txt")
    git(other, "push", "-q")
    commit(mine, "ours.txt")

    diverged = pull(mine, "\n")
    assert "have both changed" in diverged.stdout
    assert "pulled=0" in diverged.stdout

    git(mine, "checkout", "-q", "--detach")
    detached = pull(mine, "n\n")
    assert "A fixed commit is checked out" in detached.stdout
    assert detached.returncode != 0
    assert "nothing was changed" in detached.stderr


# --- upgrade: publishing the project files ---------------------------------------------------------


def publish(project: Path, answers: str, *, change: str = "") -> subprocess.CompletedProcess[str]:
    return bash(
        f"""
ORCH_USER="$(id -un)" PROJECT="{project}" NEW_KIT_COMMIT={"c" * 40}
check_publishable
{change}
if publish_project_files; then echo "=published"; else echo "=manual $COMMITTED_NOT_PUSHED"; fi
""",
        answers,
    )


CHANGE = """
mkdir -p "$PROJECT/.claude/agents" "$PROJECT/.agents/state"
echo new >"$PROJECT/.claude/agents/a b.md"; echo x >"$PROJECT/.agents/state/paused"; echo x >"$PROJECT/stray.txt"
"""


def test_publish_commits_only_the_kit_files(clones: tuple[Path, Path]) -> None:
    mine, other = clones
    result = publish(mine, "n\ny\n", change=CHANGE)

    assert "=published" in result.stdout, f"{result.stdout}\n{result.stderr}"
    git(other, "pull", "-q")
    assert git(other, "show", "--name-only", "--format=%s") == (
        "Update agent-kit to cccccccccccc\n\n.claude/agents/a b.md"
    )
    assert git(mine, "status", "--porcelain") == "?? stray.txt"


def test_publish_notes_are_kept_for_each_project(clones: tuple[Path, Path]) -> None:
    mine, other = clones
    (other / "draft.txt").write_text("x", encoding="utf-8")
    out = ok(
        f"""
ORCH_USER="$(id -un)"
PROJECT="{mine}"; register_project
PROJECT="{other}"; register_project
for_each_project note_publishable
for name in mine other; do
  select_project "$name"; recall_publishable
  echo "=$name $PUBLISH_REMOTE/$PUBLISH_BRANCH <$PUBLISH_BLOCKED>"
done
"""
    )

    assert out == "=mine origin/main <>\n=other / <it had uncommitted changes before the update>\n"


def test_publish_declined_leaves_the_changes_unstaged(clones: tuple[Path, Path]) -> None:
    mine, _ = clones
    result = publish(mine, "", change=CHANGE)  # the end of input counts as "no"

    assert "=manual 0" in result.stdout, result.stderr
    assert git(mine, "rev-parse", "HEAD") == git(mine, "rev-parse", "origin/main")
    assert git(mine, "diff", "--cached", "--name-only") == ""


def test_publish_reports_a_refused_push(clones: tuple[Path, Path]) -> None:
    mine, _ = clones
    hook = mine.parent / "origin.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    result = publish(mine, "n\ny\n", change=CHANGE)

    assert "=manual 1" in result.stdout
    assert "the push was refused" in result.stderr


def test_publish_is_blocked_unless_the_project_was_clean_and_current(clones: tuple[Path, Path]) -> None:
    mine, _ = clones
    (mine / "draft.txt").write_text("x", encoding="utf-8")
    assert "uncommitted changes before the update" in publish(mine, "").stdout

    git(mine, "add", "-A")
    git(mine, "commit", "-q", "-m", "local")
    assert "main and origin/main differ" in publish(mine, "").stdout

    git(mine, "push", "-q", "origin", "HEAD:refs/heads/topic")
    git(mine, "checkout", "-q", "-b", "topic", "--track", "origin/topic")
    assert "topic is not the default branch (main)" in publish(mine, "").stdout
