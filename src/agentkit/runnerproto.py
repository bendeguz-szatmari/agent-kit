"""Wire format between the orchestrator (O) and `agentkit-runner-exec` (the runner user R).

O sends one strict JSON request on stdin; R streams stdout lines back and ends with exactly one line
`AGENTKIT-RUNNER-RESULT <json>`. Both directions are validated with pydantic (extra=forbid): O trusts
nothing R returns, and R accepts only names (never paths) for everything it touches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

RESULT_PREFIX = "AGENTKIT-RUNNER-RESULT "
SUBCOMMANDS = ("agent", "exec", "rebase", "cleanup", "sweep")
MAX_REQUEST_BYTES = 1_000_000
MAX_PROMPT_CHARS = 300_000
MAX_OUTPUT_CHARS = 200_000
MAX_REPORT_BYTES = 64_000
MAX_SPEC_FILES = 200
MAX_SWEEP_FAILURES = 100
MAX_SPEC_FILE_BYTES = 10 * 1024 * 1024
ADMIN_DIR = ".agentkit"
DEFAULT_MAX_BUNDLE_BYTES = 2 * 1024**3  # largest outbox bundle O copies back (runner.yaml: max_bundle_bytes)

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
REF_RE = re.compile(r"^refs/(heads|remotes|tags|agentkit)/[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
BUNDLE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.bundle$")
REPORT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.md$")
ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,99}$")
EMAIL_RE = re.compile(r"^[^\s<>@]{1,100}@[^\s<>@]{1,150}$")
# Variables a request may never set for the commands R runs (identity, loader, shell startup files).
RESERVED_ENV = frozenset(
    {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "BASH_ENV", "ENV", "LD_PRELOAD", "LD_LIBRARY_PATH", "IFS"}
)


class RequestError(ValueError):
    """The request is malformed or points outside the runner's area (exit 2, nothing done)."""


def _name(value: str) -> str:
    if not NAME_RE.match(value) or value in (".", ".."):
        raise ValueError(f"invalid name: {value!r}")
    return value


def _branch(value: str) -> str:
    bad = ("..", "//", "/.", "@{", ".lock/")
    if not BRANCH_RE.match(value) or any(b in value for b in bad) or value.endswith(("/", ".", ".lock")):
        raise ValueError(f"invalid branch name: {value!r}")
    return value


def _ref(value: str) -> str:
    if not REF_RE.match(value) or ".." in value or "//" in value or "/." in value or value.endswith("/"):
        raise ValueError(f"invalid ref: {value!r}")
    return value


def _rel_path(value: str) -> str:
    path = PurePosixPath(value)
    if not value or "\x00" in value or path.is_absolute() or ".." in path.parts or len(value) > 500:
        raise ValueError(f"invalid relative path: {value!r}")
    if path.parts and path.parts[0] == ".git":
        raise ValueError(f"path inside .git: {value!r}")
    return value


def _pattern(regex: re.Pattern[str], what: str) -> AfterValidator:
    def check(value: str) -> str:
        if not regex.match(value):
            raise ValueError(f"invalid {what}: {value!r}")
        return value

    return AfterValidator(check)


def _single_line(value: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("must be a single line")
    return value


def _env(value: dict[str, str]) -> dict[str, str]:
    for key, item in value.items():
        if not ENV_NAME_RE.match(key) or key in RESERVED_ENV or key.startswith("AGENTKIT_RUNNER"):
            raise ValueError(f"env variable not allowed: {key!r}")
        if "\x00" in item:
            raise ValueError(f"NUL in env value of {key}")
    return value


Name = Annotated[str, AfterValidator(_name)]
Branch = Annotated[str, AfterValidator(_branch)]
Ref = Annotated[str, AfterValidator(_ref)]
RelPath = Annotated[str, AfterValidator(_rel_path)]
Sha = Annotated[str, _pattern(SHA_RE, "commit sha")]
BundleName = Annotated[str, _pattern(BUNDLE_RE, "bundle name (a file name in the exchange dir)")]
ReportName = Annotated[str, _pattern(REPORT_RE, "report name")]
Model = Annotated[str, _pattern(MODEL_RE, "model")]
Role = Literal["po", "architect", "developer", "qa", "infra", "release_manager", "deployer"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GitIdentity(Strict):
    name: Annotated[str, Field(min_length=1, max_length=100), AfterValidator(_single_line)]
    email: Annotated[str, _pattern(EMAIL_RE, "email")]

    def env(self) -> dict[str, str]:
        return {
            "GIT_AUTHOR_NAME": self.name,
            "GIT_AUTHOR_EMAIL": self.email,
            "GIT_COMMITTER_NAME": self.name,
            "GIT_COMMITTER_EMAIL": self.email,
        }


class ProjectCall(Strict):
    project: Name


class Base(ProjectCall):
    workspace: Name


class AgentCall(Base):
    task: Name
    role: Role
    model: Model
    prompt: Annotated[str, Field(min_length=1, max_length=MAX_PROMPT_CHARS)]
    max_turns: Annotated[int, Field(ge=1, le=1000)] | None = None
    timeout_s: Annotated[float, Field(gt=0, le=86_400)]
    branch: Branch
    bundle: BundleName | None  # None: continue in the existing clone (e.g. a rebase in progress)
    identity: GitIdentity
    commit_message: Annotated[str, Field(min_length=1, max_length=500)]
    remove_paths: tuple[RelPath, ...] = ()
    # Admin repo mode: a snapshot of the admin default branch, checked out next to the code as .agentkit/
    # (never committed); the agent's changes under .agentkit/specs/ come back through the outbox.
    admin_bundle: BundleName | None = None
    admin_ref: Ref | None = None


class StepSpec(Strict):
    name: Name
    command: Annotated[str, Field(min_length=1, max_length=20_000)]
    optional: bool = False


class ArtifactGlob(Strict):
    path: RelPath
    name: Name


class ExecCall(Base):
    commit: Sha
    ref: Ref
    bundle: BundleName
    steps: Annotated[tuple[StepSpec, ...], Field(min_length=1, max_length=50)]
    timeout_s: Annotated[float, Field(gt=0, le=86_400)]
    env: Annotated[dict[str, str], AfterValidator(_env)] = Field(default_factory=dict)
    artifacts: tuple[ArtifactGlob, ...] = ()
    outbox_name: Name | None = None


class RebaseCall(Base):
    branch: Branch
    onto_ref: Ref
    bundle: BundleName
    identity: GitIdentity
    timeout_s: Annotated[float, Field(gt=0, le=86_400)] = 600


class CleanupCall(Base):
    pass


class SweepCall(ProjectCall):
    """Remove every old workspace and outbox entry of the project that belongs to none of `keep`."""

    keep: tuple[Name, ...]


CALLS: dict[str, type[ProjectCall]] = {
    "agent": AgentCall,
    "exec": ExecCall,
    "rebase": RebaseCall,
    "cleanup": CleanupCall,
    "sweep": SweepCall,
}


def parse_call(subcommand: str, raw: str | bytes) -> ProjectCall:
    model = CALLS.get(subcommand)
    if model is None:
        raise RequestError(f"unknown subcommand: {subcommand!r}")
    if len(raw) > MAX_REQUEST_BYTES:
        raise RequestError("request too large")
    try:
        return model.model_validate_json(raw)
    except ValueError as exc:
        raise RequestError(f"invalid {subcommand} request: {exc}") from exc


# --- replies (R -> O; untrusted for O) ------------------------------------------------------------------


class AgentReply(Strict):
    bundle: BundleName | None
    rebase_in_progress: bool
    timed_out: bool
    reports: dict[ReportName, Annotated[str, Field(max_length=MAX_REPORT_BYTES)]] = Field(
        default_factory=dict, max_length=20
    )
    specs_outbox: Name | None = None  # outbox dir holding the changed files, at their specs/... paths
    specs_changed: tuple[RelPath, ...] = Field(default=(), max_length=MAX_SPEC_FILES)
    specs_deleted: tuple[RelPath, ...] = Field(default=(), max_length=MAX_SPEC_FILES)


class StepReply(Strict):
    name: Name
    returncode: int
    timed_out: bool
    duration_s: float
    output: Annotated[str, Field(max_length=MAX_OUTPUT_CHARS)]

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class ExecReply(Strict):
    steps: tuple[StepReply, ...]
    outbox: Name | None = None
    artifacts_error: Annotated[str, Field(max_length=4000)] = ""


class RebaseReply(Strict):
    clean: bool
    output: Annotated[str, Field(max_length=MAX_OUTPUT_CHARS)]
    bundle: BundleName | None


class CleanupReply(Strict):
    removed: bool


class SweepReply(Strict):
    removed: Annotated[int, Field(ge=0)]
    # work/... and outbox/... entries (partly) left behind, e.g. with files owned by container users
    failed: tuple[RelPath, ...] = Field(default=(), max_length=MAX_SWEEP_FAILURES)


def result_line(reply: BaseModel) -> str:
    return RESULT_PREFIX + reply.model_dump_json()


# --- layout shared by both sides -----------------------------------------------------------------------


@dataclass(frozen=True)
class Layout:
    """Where R works (`workspace_root`, R-owned) and where O drops bundles (`exchange`, O-owned).

    In system mode R owns the layout's runner_root (its home, `workspace_root.parent`) and everything
    below it, so R can replace any entry there, including `<project>/` and `outbox/`, with a symlink. O's
    safety does not rely on those directories being stable: it walks from `workspace_root.parent`
    (whose own parent is root's; install.sh checks it) opening every component with O_NOFOLLOW (`open_beneath`),
    copies only regular files and directories, and caps a copied bundle at `max_bundle_bytes`. In local
    mode both areas live in the O-owned `.agents/`.
    """

    workspace_root: Path
    exchange: Path
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES

    @property
    def work(self) -> Path:
        return self.workspace_root / "work"

    @property
    def outbox(self) -> Path:
        return self.workspace_root / "outbox"

    def clone(self, workspace: str) -> Path:
        return self.work / _name(workspace)
