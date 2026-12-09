"""GitLab REST wrapper (MRs, notes, commit statuses, tags, releases) and the offering/tier matrix."""

from __future__ import annotations

import logging
import os
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from agentkit.profile import AuthMode, GitLabSection, Offering, Tier

log = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 30
STATUS_TEXT_MAX = 255
STATUS_STATES = ("pending", "running", "success", "failed", "canceled", "skipped")
CONFLICT_RETRIES = 3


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
        "E-mails are sent only if the instance has SMTP configured; rely on Discord otherwise.",
        "If the instance uses an internal CA, set gitlab.ca_cert to the CA bundle path.",
    )


def api_base(section: GitLabSection) -> str:
    protocol = section.api_protocol if section.offering is Offering.SELF_MANAGED else "https"
    host = "gitlab.com" if section.offering is Offering.COM else section.host
    return f"{protocol}://{host}/api/v4"


def web_base(section: GitLabSection) -> str:
    return api_base(section).removesuffix("/api/v4")


def project_web_url(section: GitLabSection) -> str:
    return f"{web_base(section)}/{section.project_path}"


def file_web_url(section: GitLabSection, ref: str, path: str) -> str:
    return f"{project_web_url(section)}/-/blob/{ref}/{path}"


def branch_web_url(section: GitLabSection, branch: str) -> str:
    return f"{project_web_url(section)}/-/tree/{branch}"


# --- API interface -------------------------------------------------------------------------------


@dataclass(frozen=True)
class MergeRequest:
    iid: int
    web_url: str
    state: str  # opened | closed | merged | locked
    source_branch: str = ""
    merge_commit_sha: str = ""


class GitLabError(RuntimeError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class GitLabApi(Protocol):
    def version(self) -> dict[str, Any]: ...
    def user_id(self, username: str) -> int | None: ...
    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest: ...
    def get_mr(self, iid: int) -> MergeRequest: ...
    def find_open_mr(self, source: str) -> MergeRequest | None: ...
    def close_mr(self, iid: int) -> None: ...
    def comment_mr(self, iid: int, body: str) -> None: ...
    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None: ...
    def create_tag(self, tag: str, ref: str, message: str) -> None: ...
    def create_release(self, tag: str, name: str, description: str) -> None: ...
    def add_release_link(self, tag: str, name: str, url: str) -> None: ...
    def update_release(self, tag: str, description: str) -> None: ...


@dataclass
class HttpGitLab:
    section: GitLabSection
    token: str
    timeout: float = HTTP_TIMEOUT_SECONDS
    _client: httpx.Client | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, section: GitLabSection, token_env: str | None = None) -> HttpGitLab:
        env_name = token_env or section.token_env
        token = os.environ.get(env_name, "")
        if not token:
            raise GitLabError(f"GitLab token env var {env_name} is not set")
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
                raise GitLabError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc
            if response.status_code in (409, 429) and attempt < CONFLICT_RETRIES:
                time.sleep(float(response.headers.get("Retry-After", attempt)))
                continue
            if not response.is_success:
                raise GitLabError(
                    f"{method} {path}: HTTP {response.status_code}: {response.text[:300]}",
                    response.status_code,
                )
            return response.json() if response.content else None
        raise GitLabError(f"{method} {path}: retries exhausted")

    def version(self) -> dict[str, Any]:
        result: dict[str, Any] = self._request("GET", "/version")
        return result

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
        self._request("POST", f"{self._project}/merge_requests/{iid}/notes", json={"body": body[:1_000_000]})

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

    def create_tag(self, tag: str, ref: str, message: str) -> None:
        self._request(
            "POST", f"{self._project}/repository/tags", json={"tag_name": tag, "ref": ref, "message": message}
        )

    def create_release(self, tag: str, name: str, description: str) -> None:
        self._request(
            "POST",
            f"{self._project}/releases",
            json={"tag_name": tag, "name": name, "description": description},
        )

    def update_release(self, tag: str, description: str) -> None:
        self._request("PUT", f"{self._project}/releases/{quote(tag, safe='')}", json={"description": description})

    def add_release_link(self, tag: str, name: str, url: str) -> None:
        self._request(
            "POST",
            f"{self._project}/releases/{quote(tag, safe='')}/assets/links",
            json={"name": name, "url": url, "link_type": "runbook"},
        )


def _mr(data: dict[str, Any]) -> MergeRequest:
    return MergeRequest(
        iid=int(data["iid"]),
        web_url=str(data.get("web_url", "")),
        state=str(data.get("state", "")),
        source_branch=str(data.get("source_branch", "")),
        merge_commit_sha=str(data.get("merge_commit_sha") or data.get("squash_commit_sha") or ""),
    )


@dataclass
class DryRunGitLab:
    """Logs what would be called; used by --dry-run so no API traffic happens."""

    section: GitLabSection
    calls: list[str] = field(default_factory=list)

    def _note(self, text: str) -> None:
        self.calls.append(text)
        log.info("dry-run gitlab: %s %s", api_base(self.section), text)

    def version(self) -> dict[str, Any]:
        self._note("GET /version")
        return {"version": "dry-run"}

    def user_id(self, username: str) -> int | None:
        self._note(f"GET /users?username={username}")
        return 0

    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest:
        self._note(f"POST merge_requests {source}->{target} reviewer={reviewer}")
        return MergeRequest(0, "", "opened", source)

    def get_mr(self, iid: int) -> MergeRequest:
        self._note(f"GET merge_requests/{iid}")
        return MergeRequest(iid, "", "opened")

    def find_open_mr(self, source: str) -> MergeRequest | None:
        self._note(f"GET merge_requests?source_branch={source}")
        return None

    def close_mr(self, iid: int) -> None:
        self._note(f"PUT merge_requests/{iid} close")

    def comment_mr(self, iid: int, body: str) -> None:
        self._note(f"POST merge_requests/{iid}/notes")

    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None:
        self._note(f"POST statuses/{sha} {state} {name}")

    def create_tag(self, tag: str, ref: str, message: str) -> None:
        self._note(f"POST repository/tags {tag}@{ref}")

    def create_release(self, tag: str, name: str, description: str) -> None:
        self._note(f"POST releases {tag}")

    def update_release(self, tag: str, description: str) -> None:
        self._note(f"PUT releases/{tag}")

    def add_release_link(self, tag: str, name: str, url: str) -> None:
        self._note(f"POST releases/{tag}/assets/links {name}")
