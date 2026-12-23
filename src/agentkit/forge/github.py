"""GitHub: REST client (pull requests, comments, commit statuses, releases) and links.

Works with github.com and GitHub Enterprise Server. Authenticates with a fine-grained personal access token
of a dedicated agent account (see docs/integrations.md for the permissions it needs).
"""

from __future__ import annotations

import logging
import os
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from agentkit.forge.base import ForgeError, MergeRequest, ReviewFeedback, mark_agent_comment
from agentkit.profile import GitHubSection

log = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 30
API_VERSION = "2022-11-28"
TITLE_MAX = 256
BODY_MAX = 65536  # pull request bodies and comments
RELEASE_BODY_MAX = 125000
STATUS_DESCRIPTION_MAX = 140
STATUS_CONTEXT_MAX = 255
RETRIES = 3
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_RATE_LIMIT_WAIT_SECONDS = 60  # longer waits fail the call; the next cron run tries again

# GitHub commit statuses know four states; the pipeline's states map onto them.
STATUS_STATE_MAP = {
    "pending": "pending",
    "running": "pending",
    "success": "success",
    "failed": "failure",
    "canceled": "error",
    "skipped": "error",
}


def api_base(section: GitHubSection) -> str:
    return "https://api.github.com" if section.host == "github.com" else f"https://{section.host}/api/v3"


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


@dataclass(frozen=True)
class GitHubInfo:
    section: GitHubSection
    name: str = "GitHub"
    mr_term: str = "PR"
    git_username: str = "x-access-token"  # accepted with personal access tokens and GitHub App tokens

    @property
    def token_env(self) -> str:
        return self.section.token_env

    @property
    def human_reviewer(self) -> str:
        return self.section.human_reviewer

    def mr_ref(self, iid: int) -> str:
        return f"#{iid}"

    def api_url(self) -> str:
        return api_base(self.section)

    def project_url(self) -> str:
        return f"https://{self.section.host}/{self.section.repository}"

    def file_url(self, ref: str, path: str) -> str:
        return f"{self.project_url()}/blob/{ref}/{path}"

    def branch_url(self, branch: str) -> str:
        return f"{self.project_url()}/tree/{branch}"

    def describe(self) -> str:
        return (
            f"GitHub API {self.api_url()} repository={self.section.repository}; "
            f"agent identity bot_user ({self.section.bot_username})"
        )


@dataclass
class HttpGitHub:
    """GitHub REST API; satisfies ForgeApi."""

    section: GitHubSection
    token: str
    timeout: float = HTTP_TIMEOUT_SECONDS
    sleep: Callable[[float], None] = time.sleep
    transport: httpx.BaseTransport | None = None  # tests inject a mock transport
    _client: httpx.Client | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, section: GitHubSection) -> HttpGitHub:
        token = os.environ.get(section.token_env, "")
        if not token:
            raise ForgeError(f"GitHub token env var {section.token_env} is not set")
        return cls(section=section, token=token)

    @property
    def client(self) -> httpx.Client:
        if self._client is None:
            verify: ssl.SSLContext | bool = (
                ssl.create_default_context(cafile=self.section.ca_cert) if self.section.ca_cert else True
            )
            self._client = httpx.Client(
                base_url=api_base(self.section),
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": API_VERSION,
                    "User-Agent": "agent-kit",
                },
                timeout=self.timeout,
                verify=verify,
                transport=self.transport,
            )
        return self._client

    @property
    def _repo(self) -> str:
        return f"/repos/{self.section.repository}"

    @property
    def _owner(self) -> str:
        return self.section.repository.split("/", 1)[0]

    def _rate_limit_wait(self, response: httpx.Response, attempt: int) -> float | None:
        """Seconds to wait before retrying a rate-limited call, or None if it is not one."""
        if response.status_code not in (403, 429):
            return None
        retry_after = response.headers.get("Retry-After")
        if retry_after is not None:
            return float(retry_after)
        if response.headers.get("X-RateLimit-Remaining") == "0":
            reset = float(response.headers.get("X-RateLimit-Reset", "0"))
            return max(reset - time.time(), 1.0)
        return float(attempt) if response.status_code == 429 else None

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        for attempt in range(1, RETRIES + 1):
            try:
                response = self.client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                raise ForgeError(f"GitHub {method} {path}: {type(exc).__name__}: {exc}") from exc
            wait = self._rate_limit_wait(response, attempt)
            if wait is not None and attempt < RETRIES and wait <= MAX_RATE_LIMIT_WAIT_SECONDS:
                log.info("GitHub rate limit on %s %s; retrying in %.0f s", method, path, wait)
                self.sleep(wait)
                continue
            if not response.is_success:
                raise ForgeError(
                    f"GitHub {method} {path}: HTTP {response.status_code}: {response.text[:300]}",
                    response.status_code,
                )
            return response.json() if response.content else None
        raise ForgeError(f"GitHub {method} {path}: retries exhausted")

    def _pages(self, path: str) -> list[dict[str, Any]]:
        """All items of a paginated list; fails rather than returning a part of it."""
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            batch = self._request("GET", path, params={"per_page": PAGE_SIZE, "page": page}) or []
            items += batch
            if len(batch) < PAGE_SIZE:
                return items
        raise ForgeError(f"GitHub GET {path}: more than {MAX_PAGES * PAGE_SIZE} items")

    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest:
        body = {
            "head": source,
            "base": target,
            "title": _truncate(title, TITLE_MAX),
            "body": _truncate(description, BODY_MAX),
        }
        mr = _pr(self._request("POST", f"{self._repo}/pulls", json=body))
        if reviewer:
            try:
                self._request(
                    "POST", f"{self._repo}/pulls/{mr.iid}/requested_reviewers", json={"reviewers": [reviewer]}
                )
            except ForgeError as exc:  # e.g. the reviewer is not a collaborator; the PR itself is fine
                log.warning("could not request a review from %s on #%s: %s", reviewer, mr.iid, exc)
        return mr

    def get_mr(self, iid: int) -> MergeRequest:
        return _pr(self._request("GET", f"{self._repo}/pulls/{iid}"))

    def find_open_mr(self, source: str) -> MergeRequest | None:
        found = self._request(
            "GET", f"{self._repo}/pulls", params={"head": f"{self._owner}:{source}", "state": "open"}
        )
        return _pr(found[0]) if found else None

    def close_mr(self, iid: int) -> None:
        self._request("PATCH", f"{self._repo}/pulls/{iid}", json={"state": "closed"})

    def comment_mr(self, iid: int, body: str) -> None:
        self._request(
            "POST", f"{self._repo}/issues/{iid}/comments", json={"body": mark_agent_comment(body, BODY_MAX)}
        )

    def review_feedback(self, iid: int) -> list[ReviewFeedback]:
        """Review texts, inline comments and conversation comments: three lists with separate ids. The REST
        API does not tell which inline threads are resolved."""
        reviews = [
            _feedback("review", r, str(r.get("submitted_at") or ""))
            for r in self._pages(f"{self._repo}/pulls/{iid}/reviews")
            if r.get("body") and r.get("submitted_at") and r.get("state") in ("CHANGES_REQUESTED", "COMMENTED")
        ]
        inline = [
            _feedback("inline", c, str(c["created_at"])) for c in self._pages(f"{self._repo}/pulls/{iid}/comments")
        ]
        general = [
            _feedback("comment", c, str(c["created_at"]))
            for c in self._pages(f"{self._repo}/issues/{iid}/comments")
        ]
        return reviews + inline + general

    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None:
        if state not in STATUS_STATE_MAP:
            raise ValueError(f"invalid commit status state {state}")
        body = {
            "state": STATUS_STATE_MAP[state],
            "context": name[:STATUS_CONTEXT_MAX],
            "description": _truncate(description, STATUS_DESCRIPTION_MAX),
        }
        if target_url:
            body["target_url"] = target_url
        self._request("POST", f"{self._repo}/statuses/{sha}", json=body)

    def create_release(self, tag: str, name: str, description: str) -> None:
        self._request(
            "POST",
            f"{self._repo}/releases",
            json={"tag_name": tag, "name": name, "body": _truncate(description, RELEASE_BODY_MAX)},
        )

    def update_release(self, tag: str, description: str) -> None:
        release = self._request("GET", f"{self._repo}/releases/tags/{quote(tag, safe='')}")
        self._request(
            "PATCH",
            f"{self._repo}/releases/{int(release['id'])}",
            json={"body": _truncate(description, RELEASE_BODY_MAX)},
        )

    def upload(self, name: str, content: bytes) -> str | None:
        return None  # GitHub has no upload API for issue or PR attachments


def _feedback(kind: str, data: dict[str, Any], created_at: str) -> ReviewFeedback:
    line = data.get("line") or data.get("original_line")  # line is null once the code under it changed
    return ReviewFeedback(
        id=f"{kind}:{data['id']}",
        author=str((data.get("user") or {}).get("login", "")),  # user is null for deleted accounts
        body=str(data.get("body") or ""),
        created_at=created_at,
        path=str(data.get("path") or ""),
        line=int(line) if line else None,
    )


def _pr(data: dict[str, Any]) -> MergeRequest:
    if data.get("merged") or data.get("merged_at"):
        state = "merged"
    elif data.get("state") == "closed":
        state = "closed"
    else:
        state = "opened"
    head = data.get("head") or {}
    return MergeRequest(
        iid=int(data["number"]),
        web_url=str(data.get("html_url", "")),
        state=state,
        source_branch=str(head.get("ref", "")),
        merge_commit_sha=str(data.get("merge_commit_sha") or "") if state == "merged" else "",
    )
