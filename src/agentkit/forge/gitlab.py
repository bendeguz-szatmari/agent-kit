"""GitLab: REST client (MRs, notes, commit statuses, releases), links and the offering/tier matrix."""

from __future__ import annotations

import logging
import os
import ssl
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from agentkit.forge.base import STATUS_STATES, ForgeError, MergeRequest, ReviewFeedback, mark_agent_comment
from agentkit.profile import AuthMode, GitLabSection, Offering, Tier

log = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 30
STATUS_TEXT_MAX = 255
CONFLICT_RETRIES = 3
NOTE_MAX = 1_000_000
PAGE_SIZE = 100
MAX_PAGES = 20


# --- offering / tier matrix (single source of truth) ------------------------------------------------


@dataclass(frozen=True)
class Matrix:
    recommended_auth: AuthMode
    allowed_auth: tuple[AuthMode, ...]
    identity_help: str
    email_note: str
    tls_note: str


def matrix(offering: Offering, tier: Tier) -> Matrix:
    token_scopes = "Developer role, scopes `api` + `write_repository`, expiry date set"
    if offering is Offering.COM and tier is Tier.FREE:
        return Matrix(
            AuthMode.BOT_USER,
            (AuthMode.BOT_USER,),
            "Create a dedicated GitLab.com account for the agents, add it to the project with the "
            f"Developer role, and create a personal access token for it ({token_scopes}). Project access "
            "tokens need Premium/Ultimate on GitLab.com.",
            "GitLab.com sends merge request e-mails.",
            "Public CA; no ca_cert needed.",
        )
    if offering is Offering.COM:
        return Matrix(
            AuthMode.PROJECT_TOKEN,
            (AuthMode.PROJECT_TOKEN, AuthMode.BOT_USER),
            f"Create a project access token (Settings > Access tokens; {token_scopes}).",
            "GitLab.com sends merge request e-mails.",
            "Public CA; no ca_cert needed.",
        )
    return Matrix(
        AuthMode.PROJECT_TOKEN,
        (AuthMode.PROJECT_TOKEN, AuthMode.BOT_USER),
        f"Create a project access token (available on every self-managed tier; {token_scopes}).",
        "E-mails are sent only if the instance has SMTP configured; rely on Discord or Slack otherwise.",
        "If the instance uses an internal CA, set gitlab.ca_cert to the CA bundle path.",
    )


def api_base(section: GitLabSection) -> str:
    protocol = section.api_protocol if section.offering is Offering.SELF_MANAGED else "https"
    host = "gitlab.com" if section.offering is Offering.COM else section.host
    return f"{protocol}://{host}/api/v4"


def web_base(section: GitLabSection) -> str:
    return api_base(section).removesuffix("/api/v4")


@dataclass(frozen=True)
class GitLabInfo:
    section: GitLabSection
    name: str = "GitLab"
    mr_term: str = "MR"
    git_username: str = "oauth2"  # GitLab accepts any username with a token; oauth2 is the documented one

    @property
    def token_env(self) -> str:
        return self.section.token_env

    @property
    def human_reviewer(self) -> str:
        return self.section.human_reviewer

    def mr_ref(self, iid: int) -> str:
        return f"!{iid}"

    def api_url(self) -> str:
        return api_base(self.section)

    def project_url(self) -> str:
        return f"{web_base(self.section)}/{self.section.project_path}"

    def file_url(self, ref: str, path: str) -> str:
        return f"{self.project_url()}/-/blob/{ref}/{path}"

    def branch_url(self, branch: str) -> str:
        return f"{self.project_url()}/-/tree/{branch}"

    def describe(self) -> str:
        identity = self.section.auth_mode.value + (
            f" ({self.section.bot_username})" if self.section.bot_username else ""
        )
        return f"GitLab API {self.api_url()} project={self.section.project_path}; agent identity {identity}"


# --- REST client ------------------------------------------------------------------------------------


@dataclass
class HttpGitLab:
    """GitLab REST API v4; satisfies ForgeApi."""

    section: GitLabSection
    token: str
    timeout: float = HTTP_TIMEOUT_SECONDS
    _client: httpx.Client | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, section: GitLabSection, token_env: str | None = None) -> HttpGitLab:
        env_name = token_env or section.token_env
        token = os.environ.get(env_name, "")
        if not token:
            raise ForgeError(f"GitLab token env var {env_name} is not set")
        return cls(section=section, token=token)

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            verify: ssl.SSLContext | bool = (
                ssl.create_default_context(cafile=self.section.ca_cert) if self.section.ca_cert else True
            )
            self._client = httpx.Client(
                base_url=api_base(self.section),
                headers={"PRIVATE-TOKEN": self.token, "User-Agent": "agent-kit"},
                timeout=self.timeout,
                verify=verify,
            )
        return self._client

    @property
    def _project(self) -> str:
        return f"/projects/{quote(self.section.project_path, safe='')}"

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in range(1, CONFLICT_RETRIES + 1):
            try:
                response = self.client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise ForgeError(f"GitLab {method} {path}: {type(exc).__name__}: {exc}") from exc
            if response.status_code in (409, 429) and attempt < CONFLICT_RETRIES:
                time.sleep(float(response.headers.get("Retry-After", attempt)))
                continue
            if not response.is_success:
                raise ForgeError(
                    f"GitLab {method} {path}: HTTP {response.status_code}: {response.text[:300]}",
                    response.status_code,
                )
            return response.json() if response.content else None
        raise ForgeError(f"GitLab {method} {path}: retries exhausted")

    def _pages(self, path: str) -> list[dict[str, Any]]:
        """All items of a paginated list; fails rather than returning a part of it."""
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            batch = self._request("GET", path, params={"per_page": PAGE_SIZE, "page": page}) or []
            items += batch
            if len(batch) < PAGE_SIZE:
                return items
        raise ForgeError(f"GitLab GET {path}: more than {MAX_PAGES * PAGE_SIZE} items")

    def user_id(self, username: str) -> int | None:
        users = self._request("GET", "/users", params={"username": username})
        return int(users[0]["id"]) if users else None

    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest:
        body: dict[str, Any] = {
            "source_branch": source,
            "target_branch": target,
            "title": title[:255],
            "description": description[:1_000_000],
            "remove_source_branch": True,
        }
        reviewer_id = self.user_id(reviewer) if reviewer else None
        if reviewer_id is not None:
            body["reviewer_ids"] = [reviewer_id]
        return _mr(self._request("POST", f"{self._project}/merge_requests", json=body))

    def get_mr(self, iid: int) -> MergeRequest:
        return _mr(self._request("GET", f"{self._project}/merge_requests/{iid}"))

    def find_open_mr(self, source: str) -> MergeRequest | None:
        found = self._request(
            "GET", f"{self._project}/merge_requests", params={"source_branch": source, "state": "opened"}
        )
        return _mr(found[0]) if found else None

    def close_mr(self, iid: int) -> None:
        self._request("PUT", f"{self._project}/merge_requests/{iid}", json={"state_event": "close"})

    def comment_mr(self, iid: int, body: str) -> None:
        self._request(
            "POST",
            f"{self._project}/merge_requests/{iid}/notes",
            json={"body": mark_agent_comment(body, NOTE_MAX)},
        )

    def review_feedback(self, iid: int) -> list[ReviewFeedback]:
        discussions = self._pages(f"{self._project}/merge_requests/{iid}/discussions")
        return [
            _feedback(note)
            for discussion in discussions
            for note in discussion.get("notes") or []
            if not note.get("system") and not note.get("resolved")
        ]

    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None:
        if state not in STATUS_STATES:
            raise ValueError(f"invalid commit status state {state}")
        body = {"state": state, "name": name, "description": description[:STATUS_TEXT_MAX]}
        if ref:
            body["ref"] = ref[:STATUS_TEXT_MAX]
        if target_url:
            body["target_url"] = target_url[:STATUS_TEXT_MAX]
        self._request("POST", f"{self._project}/statuses/{sha}", json=body)

    def create_release(self, tag: str, name: str, description: str) -> None:
        self._request(
            "POST",
            f"{self._project}/releases",
            json={"tag_name": tag, "name": name, "description": description},
        )

    def update_release(self, tag: str, description: str) -> None:
        self._request("PUT", f"{self._project}/releases/{quote(tag, safe='')}", json={"description": description})

    def upload(self, name: str, content: bytes) -> str | None:
        data = self._request("POST", f"{self._project}/uploads", files={"file": (name, content)})
        markdown = data.get("markdown") if isinstance(data, dict) else None
        return str(markdown) if markdown else None


def _feedback(note: dict[str, Any]) -> ReviewFeedback:
    position = note.get("position") or {}
    line = position.get("new_line") or position.get("old_line")
    return ReviewFeedback(
        id=f"note:{note['id']}",
        author=str((note.get("author") or {}).get("username", "")),
        body=str(note.get("body") or ""),
        created_at=str(note["created_at"]),
        path=str(position.get("new_path") or position.get("old_path") or ""),
        line=int(line) if line else None,
    )


def _mr(data: dict[str, Any]) -> MergeRequest:
    return MergeRequest(
        iid=int(data["iid"]),
        web_url=str(data.get("web_url", "")),
        state=str(data.get("state", "")),
        source_branch=str(data.get("source_branch", "")),
        merge_commit_sha=str(data.get("merge_commit_sha") or data.get("squash_commit_sha") or ""),
    )
