"""What the orchestrator needs from the git host ("forge"): change requests, comments, commit statuses and
releases, plus the host's links and wording.

Internally a change request is called an MR whatever the host calls it (a GitLab merge request, a GitHub
pull request); `ForgeInfo` gives the user-facing words.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger(__name__)

STATUS_STATES = ("pending", "running", "success", "failed", "canceled", "skipped")
MR_STATES = ("opened", "closed", "merged")


@dataclass(frozen=True)
class MergeRequest:
    iid: int  # the number shown to people: !12 on GitLab, #12 on GitHub
    web_url: str
    state: str  # opened | closed | merged (GitLab may also report locked)
    source_branch: str = ""
    merge_commit_sha: str = ""


@dataclass(frozen=True)
class ReviewFeedback:
    """One comment on an MR, by anyone; the caller decides whose comments count."""

    id: str  # unique within the MR, e.g. "inline:12"
    author: str
    body: str
    created_at: str
    path: str = ""  # inline comments: the file and line they are on
    line: int | None = None


# Ends every comment agent-kit posts (invisible when rendered), so it never takes its own words for feedback.
AGENT_COMMENT_MARKER = "<!-- agent-kit -->"


def mark_agent_comment(body: str, limit: int) -> str:
    suffix = f"\n\n{AGENT_COMMENT_MARKER}"
    room = limit - len(suffix)
    return (body if len(body) <= room else body[: room - 1] + "…") + suffix


def is_agent_comment(body: str) -> bool:
    return body.rstrip().endswith(AGENT_COMMENT_MARKER)


class ForgeError(RuntimeError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class ForgeApi(Protocol):
    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest: ...
    def get_mr(self, iid: int) -> MergeRequest: ...
    def find_open_mr(self, source: str) -> MergeRequest | None: ...
    def close_mr(self, iid: int) -> None: ...
    def comment_mr(self, iid: int, body: str) -> None: ...
    def review_feedback(self, iid: int) -> list[ReviewFeedback]:
        """Every open comment on the MR, without system notes, resolved threads and approvals."""
        ...

    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None: ...
    def create_release(self, tag: str, name: str, description: str) -> None: ...
    def update_release(self, tag: str, description: str) -> None: ...
    def upload(self, name: str, content: bytes) -> str | None:
        """Attach a file to the project for use in an MR description: its Markdown, or None when the forge
        has no such API (GitHub)."""
        ...


class ForgeInfo(Protocol):
    """Links, wording and credentials of the configured host; pure, no network."""

    @property
    def name(self) -> str: ...  # GitLab | GitHub
    @property
    def mr_term(self) -> str: ...  # MR | PR
    @property
    def token_env(self) -> str: ...
    @property
    def human_reviewer(self) -> str: ...
    @property
    def git_username(self) -> str: ...  # username git sends with the token over HTTPS
    def mr_ref(self, iid: int) -> str: ...  # !12 | #12
    def api_url(self) -> str: ...
    def project_url(self) -> str: ...
    def file_url(self, ref: str, path: str) -> str: ...
    def branch_url(self, branch: str) -> str: ...
    def describe(self) -> str: ...  # one line for --dry-run: API, project and agent identity


@dataclass
class DryRunForge:
    """Logs what would be called; used by --dry-run so no API traffic happens."""

    info: ForgeInfo
    calls: list[str] = field(default_factory=list)

    def _note(self, text: str) -> None:
        self.calls.append(text)
        log.info("dry-run %s: %s %s", self.info.name, self.info.api_url(), text)

    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest:
        self._note(f"create {self.info.mr_term} {source}->{target} reviewer={reviewer}")
        return MergeRequest(0, "", "opened", source)

    def get_mr(self, iid: int) -> MergeRequest:
        self._note(f"get {self.info.mr_ref(iid)}")
        return MergeRequest(iid, "", "opened")

    def find_open_mr(self, source: str) -> MergeRequest | None:
        self._note(f"find open {self.info.mr_term} from {source}")
        return None

    def close_mr(self, iid: int) -> None:
        self._note(f"close {self.info.mr_ref(iid)}")

    def comment_mr(self, iid: int, body: str) -> None:
        self._note(f"comment on {self.info.mr_ref(iid)}")

    def review_feedback(self, iid: int) -> list[ReviewFeedback]:
        self._note(f"read review comments of {self.info.mr_ref(iid)}")
        return []

    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None:
        self._note(f"commit status {sha} {state} {name}")

    def create_release(self, tag: str, name: str, description: str) -> None:
        self._note(f"create release {tag}")

    def update_release(self, tag: str, description: str) -> None:
        self._note(f"update release {tag}")

    def upload(self, name: str, content: bytes) -> str | None:
        self._note(f"upload {name} ({len(content)} bytes)")
        return None
