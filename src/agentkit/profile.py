"""Project profile (.agents/profile.yaml): pydantic models, loading and `agentkit-validate`."""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agentkit import EXIT_CONFIG, EXIT_OK
from agentkit.backlog import BacklogError, infra_task_problems, load_backlog
from agentkit.paths import ProjectPaths, find_project_root

TODO = "TODO"
ROLES = ("po", "architect", "developer", "qa", "infra", "release_manager", "deployer")


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Forge(StrEnum):
    """The git host the project lives on; the profile names it explicitly."""

    GITLAB = "gitlab"
    GITHUB = "github"


class Offering(StrEnum):
    COM = "gitlab.com"
    SELF_MANAGED = "self-managed"


class Tier(StrEnum):
    FREE = "free"
    PREMIUM = "premium"
    ULTIMATE = "ultimate"


class AuthMode(StrEnum):
    PROJECT_TOKEN = "project_token"
    BOT_USER = "bot_user"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class ProjectSection(Frozen):
    name: str
    description: str
    repo_default_branch: str = "main"


class GitLabSection(Frozen):
    offering: Offering
    host: str
    tier: Tier = Tier.FREE
    api_protocol: Literal["http", "https"] = "https"
    ca_cert: str = ""
    auth_mode: AuthMode
    bot_username: str = ""
    project_path: str
    token_env: str = "GITLAB_TOKEN"
    human_reviewer: str

    @model_validator(mode="after")
    def _check(self) -> GitLabSection:
        if self.auth_mode is AuthMode.BOT_USER and not self.bot_username:
            raise ValueError("bot_username is required when auth_mode is bot_user")
        if self.offering is Offering.COM:
            if self.api_protocol != "https" or self.ca_cert:
                raise ValueError("api_protocol/ca_cert are self-managed only; gitlab.com uses https")
            if self.auth_mode is AuthMode.PROJECT_TOKEN and self.tier is Tier.FREE:
                raise ValueError(
                    "project access tokens need Premium/Ultimate on gitlab.com; use auth_mode: bot_user"
                )
        if "/" not in self.project_path:
            raise ValueError("project_path must be the full path, e.g. group/project")
        return self


class GitHubSection(Frozen):
    host: str = "github.com"  # or a GitHub Enterprise Server host
    repository: str  # owner/name
    ca_cert: str = ""  # GitHub Enterprise Server only: CA bundle of an internal CA
    bot_username: str  # the dedicated agent account that owns the token
    token_env: str = "GITHUB_TOKEN"
    human_reviewer: str

    @model_validator(mode="after")
    def _check(self) -> GitHubSection:
        if self.repository.count("/") != 1 or not all(self.repository.split("/")):
            raise ValueError("repository must be owner/name, e.g. acme/shop")
        if not self.host or "/" in self.host:
            raise ValueError("host must be a host name, e.g. github.com or github.example.com")
        if self.host == "github.com" and self.ca_cert:
            raise ValueError("ca_cert is for GitHub Enterprise Server only; github.com uses a public CA")
        if self.bot_username.lower() == self.human_reviewer.lower():
            raise ValueError(
                "bot_username must be a dedicated agent account, not human_reviewer: GitHub cannot request a "
                "review from the author of a pull request"
            )
        return self


BRANCH_NAME_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]+$")
REMOTE_URL_RE = re.compile(r"^(https://|ssh://|file://|/|[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:)[^\s]*$")


class AdminRepoSection(Frozen):
    """agent-kit's files live in a separate admin repository (the one holding this profile); the code is in
    the repository at code_remote_url, which the forge section describes."""

    code_remote_url: str
    default_branch: str = "main"

    @model_validator(mode="after")
    def _url(self) -> AdminRepoSection:
        if not REMOTE_URL_RE.match(self.code_remote_url):
            raise ValueError(
                "admin_repo.code_remote_url must be a git URL (ssh://, https://, file://, user@host:path) "
                "or an absolute path"
            )
        if not BRANCH_NAME_RE.match(self.default_branch):
            raise ValueError("admin_repo.default_branch is not a valid branch name")
        return self


class GitSection(Frozen):
    agent_name: str = "agent-kit"
    agent_email: str

    @model_validator(mode="after")
    def _email(self) -> GitSection:
        if "@" not in self.agent_email:
            raise ValueError("agent_email must be an e-mail address")
        return self


class FrameworkSection(Frozen):
    framework: str
    ui_library: str = "none"


class DatabaseSection(Frozen):
    engine: str
    orm_or_driver: str
    migrations: str


class TestingSection(Frozen):
    unit: str
    e2e: str


REQUIRED_COMMANDS = ("install", "build", "lint", "test_unit")


class StackSection(Frozen):
    languages: list[str] = Field(min_length=1)
    backend: FrameworkSection
    frontend: FrameworkSection
    database: DatabaseSection
    build_tool: str
    testing: TestingSection
    commands: dict[str, str]
    conventions: list[str] = Field(default_factory=list)
    forbidden: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _commands(self) -> StackSection:
        missing = [c for c in REQUIRED_COMMANDS if not self.commands.get(c, "").strip()]
        if missing:
            raise ValueError(f"stack.commands is missing: {', '.join(missing)}")
        return self


class GateSection(Frozen):
    steps: list[str] = Field(min_length=1)
    timeout_minutes: int = Field(default=30, gt=0)
    status_name: str = "agentkit/gate"


class ArtifactSpec(Frozen):
    path: str
    name: str

    @model_validator(mode="after")
    def _safe(self) -> ArtifactSpec:
        if self.path.startswith("/") or ".." in Path(self.path).parts:
            raise ValueError("artifact path must be relative to the checkout")
        if "/" in self.name or self.name in ("", ".", "..", "manifest.json"):
            raise ValueError("artifact name must be a plain file/dir name")
        return self


class BuildSection(Frozen):
    command: str
    env: dict[str, str] = Field(default_factory=dict)
    artifacts: list[ArtifactSpec] = Field(min_length=1)
    timeout_minutes: int = Field(default=30, gt=0)
    keep_last: int = Field(default=10, ge=1)


class Playbooks(Frozen):
    deploy: str = "deploy.yml"
    rollback: str = "rollback.yml"
    provision: str = "provision.yml"


class Environment(Frozen):
    inventory: str
    approval: Literal["auto", "human"]
    smoke_check: str


class HostSpec(Frozen):
    host: str
    roles: list[str] = Field(default_factory=list)


class Targets(Frozen):
    os: str
    hosts: dict[str, list[HostSpec]]
    domain: dict[str, str] = Field(default_factory=dict)
    tls: Literal["letsencrypt", "provided", "none"]
    runtime_notes: str = ""


class DeploySection(Frozen):
    tool: Literal["ansible"] = "ansible"
    playbook_dir: str = "deploy/ansible"
    playbooks: Playbooks = Playbooks()
    environments: dict[str, Environment]
    targets: Targets
    extra_vars_allowed: list[str] = Field(default_factory=lambda: ["app_version", "artifact_dir"])
    download_allowlist: list[str] = Field(default_factory=list)
    vault_password_file: str
    ssh_user: str
    deploy_os_user: str = "deploy"

    @model_validator(mode="after")
    def _check(self) -> DeploySection:
        if not self.environments:
            raise ValueError("at least one environment is required")
        if not self.vault_password_file.startswith("/"):
            raise ValueError("vault_password_file must be an absolute path outside the repo")
        if sorted(self.extra_vars_allowed) != ["app_version", "artifact_dir"]:
            raise ValueError("extra_vars_allowed must be exactly [app_version, artifact_dir]")
        unknown = set(self.targets.hosts) - set(self.environments)
        if unknown:
            raise ValueError(f"targets.hosts lists unknown environments: {sorted(unknown)}")
        return self


class ModelsSection(Frozen):
    po: str = "opus"
    architect: str = "opus"
    developer: str = "opus"
    qa: str = "sonnet"
    infra: str = "opus"
    release_manager: str = "sonnet"
    deployer: str = "sonnet"

    def for_role(self, role: str) -> str:
        return str(getattr(self, role.replace("-", "_")))


class BudgetSection(Frozen):
    usage_source: Literal["runs", "statusline", "none"] = "statusline"
    weekly_downgrade_dev_at: float = 60
    weekly_qa_only_at: float = 85
    weekly_stop_at: float = 95
    five_hour_stop_at: float = 90
    max_qa_retries: int = Field(default=3, ge=1)
    max_developer_continues: int = Field(default=3, ge=0)
    max_tasks_per_run: int = Field(default=1, ge=1)
    max_turns: dict[str, int] = Field(default_factory=dict)
    agent_timeout_minutes: int = Field(default=60, gt=0)


MrDescription = Literal["summary", "goal", "full"]


class WorkflowSection(Frozen):
    max_open_mrs: int = Field(default=3, ge=1)
    auto_rebase_open_mrs: bool = True
    auto_resume_on_backlog_edit: bool = True
    address_review_feedback: bool = True
    review_settle_minutes: int = Field(default=10, ge=0)
    mr_description: MrDescription = "full"


class DiscordSection(Frozen):
    alerts_webhook_env: str = "DISCORD_WEBHOOK_ALERTS"
    log_webhook_env: str = "DISCORD_WEBHOOK_LOG"
    mention_user_id: str = ""


class SlackSection(Frozen):
    alerts_webhook_env: str = "SLACK_WEBHOOK_ALERTS"
    log_webhook_env: str = "SLACK_WEBHOOK_LOG"
    mention_user_id: str = ""


SLACK_MEMBER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,}$")


class DailySummary(Frozen):
    enabled: bool = True
    time: str = "08:00"


DEFAULT_EVENTS: dict[str, Severity] = {
    "deploy_failed_production": Severity.CRITICAL,
    "deploy_failed_staging": Severity.HIGH,
    "build_failed": Severity.HIGH,
    "production_approval_needed": Severity.HIGH,
    "needs_human": Severity.NORMAL,
    "blocked": Severity.NORMAL,
    "gate_failed_after_qa_pass": Severity.NORMAL,
    "runner_unavailable": Severity.HIGH,
    "disk_low": Severity.NORMAL,
    "mr_ready_for_review": Severity.LOW,
    "wip_limit_reached": Severity.LOW,
}


class NotificationsSection(Frozen):
    channel: Literal["discord", "slack", "none"] = "discord"
    discord: DiscordSection = DiscordSection()
    slack: SlackSection = SlackSection()
    events: dict[str, Severity] = Field(default_factory=lambda: dict(DEFAULT_EVENTS))
    disk_warn_percent: int = Field(default=90, ge=1, le=100)
    daily_summary: DailySummary = DailySummary()

    @model_validator(mode="after")
    def _mention(self) -> NotificationsSection:
        if self.channel == "discord" and not self.discord.mention_user_id.isdigit():
            raise ValueError("discord.mention_user_id must be your numeric Discord user ID")
        if self.channel == "slack" and not SLACK_MEMBER_ID_RE.match(self.slack.mention_user_id):
            raise ValueError("slack.mention_user_id must be your Slack member ID (e.g. U012AB3CD)")
        return self

    @property
    def webhooks(self) -> DiscordSection | SlackSection:
        """Webhook env vars and mention ID of the selected channel (Discord's when the channel is none)."""
        return self.slack if self.channel == "slack" else self.discord


class Profile(Frozen):
    project: ProjectSection
    forge: Forge
    gitlab: GitLabSection | None = None
    github: GitHubSection | None = None
    git: GitSection
    stack: StackSection
    gate: GateSection
    # Both or neither: without them the pipeline ends at the merged MR (no builds, releases or deploys).
    build: BuildSection | None = None
    deploy: DeploySection | None = None
    models: ModelsSection = ModelsSection()
    budget: BudgetSection = BudgetSection()
    workflow: WorkflowSection = WorkflowSection()
    notifications: NotificationsSection
    admin_repo: AdminRepoSection | None = None

    @model_validator(mode="after")
    def _forge_section(self) -> Profile:
        present = {Forge.GITLAB: self.gitlab is not None, Forge.GITHUB: self.github is not None}
        if not present[self.forge]:
            raise ValueError(f"forge is {self.forge.value}, so the {self.forge.value} section is required")
        extra = [f.value for f, there in present.items() if there and f is not self.forge]
        if extra:
            raise ValueError(f"forge is {self.forge.value}: remove the {', '.join(extra)} section")
        return self

    @model_validator(mode="after")
    def _build_and_deploy(self) -> Profile:
        if (self.build is None) != (self.deploy is None):
            raise ValueError(
                "build and deploy go together: keep both sections, or remove both to end at the merged MR"
            )
        return self

    @model_validator(mode="after")
    def _gate_steps(self) -> Profile:
        unknown = [s for s in self.gate.steps if s not in self.stack.commands]
        if unknown:
            raise ValueError(f"gate.steps not defined in stack.commands: {', '.join(unknown)}")
        return self

    @property
    def default_branch(self) -> str:
        """The code repository's default branch."""
        return self.project.repo_default_branch

    @property
    def admin_mode(self) -> bool:
        return self.admin_repo is not None

    @property
    def admin_default_branch(self) -> str:
        """The default branch of the repository holding agent-kit's files (the code repo in-repo)."""
        return self.admin_repo.default_branch if self.admin_repo is not None else self.default_branch

    @property
    def deploy_enabled(self) -> bool:
        return self.deploy is not None

    @property
    def playbook_dir(self) -> str | None:
        """The deployment code's folder, or None when deploy is off."""
        return self.deploy.playbook_dir if self.deploy is not None else None

    def require_deploy(self) -> tuple[BuildSection, DeploySection]:
        """The build and deploy sections; raises when deploy is off (callers that only run with deploy)."""
        if self.build is None or self.deploy is None:
            raise DeployDisabledError("deploy is off in the profile (no build and deploy sections)")
        return self.build, self.deploy

    @property
    def build_section(self) -> BuildSection:
        return self.require_deploy()[0]

    @property
    def deploy_section(self) -> DeploySection:
        return self.require_deploy()[1]

    def command(self, name: str) -> str:
        return self.stack.commands[name]


class DeployDisabledError(RuntimeError):
    pass


class ProfileError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def find_todos(data: Any, prefix: str = "") -> Iterator[str]:
    """Yield dotted field paths whose value is still the TODO placeholder."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield from find_todos(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(data, list):
        for index, value in enumerate(data):
            yield from find_todos(value, f"{prefix}[{index}]")
    elif isinstance(data, str) and data.strip().upper().startswith(TODO):
        yield prefix


def parse_profile(raw: Any) -> Profile:
    if not isinstance(raw, dict):
        raise ProfileError(["profile.yaml must be a mapping"])
    todos = [f"{path}: still TODO" for path in find_todos(raw)]
    if todos:
        raise ProfileError(todos)
    if "forge" not in raw and "gitlab" in raw:
        raise ProfileError(["forge: required since GitHub support; add `forge: gitlab` to the profile"])
    try:
        return Profile.model_validate(raw)
    except ValidationError as exc:
        raise ProfileError([_format_error(err) for err in exc.errors()]) from exc


def _format_error(err: Any) -> str:
    location = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
    return f"{location}: {err.get('msg', 'invalid')}"


def load_profile(path: Path) -> Profile:
    if not path.is_file():
        raise ProfileError([f"{path}: file not found (run install.sh, then /configure-project)"])
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ProfileError([f"{path}: invalid YAML: {exc}"]) from exc
    return parse_profile(raw)


def domain_problems(path: Path) -> list[str]:
    if not path.is_file():
        return [f"{path}: file not found"]
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return [f"{path}: empty"]
    return [
        f"{path}:{number}: still contains TODO"
        for number, line in enumerate(text.splitlines(), start=1)
        if TODO in line
    ]


DESIGN_WARN_BYTES = 20 * 1024**2


def design_size_warning(root: Path, limit: int = DESIGN_WARN_BYTES) -> str:
    """A warning when design/ is large: every task clone and runner bundle carries it ('' otherwise)."""
    design = root / "design"
    if not design.is_dir():
        return ""
    total = sum(p.lstat().st_size for p in design.rglob("*") if p.is_file() and not p.is_symlink())
    if total <= limit:
        return ""
    return (
        f"design/ holds {total / 1024**2:.0f} MB; every task clone carries it. Keep large source files "
        "(design tool exports, videos) elsewhere and commit only what the agents need."
    )


def validate_project(paths: ProjectPaths) -> tuple[Profile | None, list[str]]:
    """Full validation used by `agentkit-validate` and the orchestrator's pre-flight."""

    problems: list[str] = []
    profile: Profile | None = None
    try:
        profile = load_profile(paths.profile)
    except ProfileError as exc:
        problems.extend(f"profile: {p}" for p in exc.problems)
    problems.extend(f"domain: {p}" for p in domain_problems(paths.domain))
    try:
        tasks = load_backlog(paths.backlog)
    except BacklogError as exc:
        problems.extend(f"backlog: {p}" for p in exc.problems)
    else:
        if profile is not None and not profile.deploy_enabled:
            problems.extend(f"backlog: {p}" for p in infra_task_problems(tasks))
    return (profile if not problems else None), problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentkit-validate", description=__doc__)
    parser.add_argument("--project", type=Path, default=None, help="project root (default: autodetect)")
    parser.add_argument("--dry-run", action="store_true", help="accepted for consistency; read-only anyway")
    args = parser.parse_args(argv)
    paths = ProjectPaths(args.project.resolve() if args.project else find_project_root())
    _, problems = validate_project(paths)
    if problems:
        print(f"Validation failed for {paths.root}:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return EXIT_CONFIG
    warning = design_size_warning(paths.root)
    if warning:
        print(f"WARNING: {warning}", file=sys.stderr)
    print(f"OK: {paths.root} profile, domain and backlog are valid")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
