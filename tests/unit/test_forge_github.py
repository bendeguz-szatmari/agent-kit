"""Tests for agentkit.forge.github: REST calls against a mock transport, links and forge selection."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from agentkit.forge import DryRunForge, dry_run_forge, forge_info, http_forge
from agentkit.forge.base import (
    AGENT_COMMENT_MARKER,
    STATUS_STATES,
    ForgeError,
    is_agent_comment,
    mark_agent_comment,
)
from agentkit.forge.github import STATUS_STATE_MAP, GitHubInfo, HttpGitHub, api_base
from agentkit.profile import GitHubSection, parse_profile

SHA = "b" * 40
REPO = "/repos/acme/shop"


def section(**overrides: Any) -> GitHubSection:
    base = {"repository": "acme/shop", "bot_username": "acme-agent", "human_reviewer": "alice"}
    return GitHubSection.model_validate({**base, **overrides})


@dataclass
class Stub:
    """Answers requests from a route table and records them."""

    routes: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def on(self, method: str, path: str, status: int = 200, payload: Any = None, headers: Any = None) -> None:
        self.routes[(method, path)] = lambda _request: httpx.Response(status, json=payload, headers=headers)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get((request.method, request.url.path))
        return route(request) if route else httpx.Response(404, json={"message": "Not Found"})

    def body(self, index: int) -> Any:
        return json.loads(self.requests[index].content)

    def calls(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]


def api(stub: Stub, sleeps: list[float] | None = None, **overrides: Any) -> HttpGitHub:
    return HttpGitHub(
        section=section(**overrides),
        token="secret-token",
        transport=httpx.MockTransport(stub.handle),
        sleep=(sleeps.append if sleeps is not None else lambda _s: None),
    )


def pr(number: int, state: str = "open", merged: bool = False, branch: str = "feat/T-0001") -> dict[str, Any]:
    return {
        "number": number,
        "html_url": f"https://github.com/acme/shop/pull/{number}",
        "state": state,
        "merged": merged,
        "merged_at": "2026-12-17T10:00:00Z" if merged else None,
        "merge_commit_sha": SHA,  # GitHub fills it in for open PRs too (test merge commit)
        "head": {"ref": branch},
    }


def test_create_pr_requests_review_and_sends_auth_headers() -> None:
    stub = Stub()
    stub.on("POST", f"{REPO}/pulls", 201, pr(7))
    stub.on("POST", f"{REPO}/pulls/7/requested_reviewers", 201, {})

    mr = api(stub).create_mr("feat/T-0001", "main", "T-0001: Greeting", "desc", "alice")

    assert (mr.iid, mr.state, mr.source_branch, mr.merge_commit_sha) == (7, "opened", "feat/T-0001", "")
    assert mr.web_url == "https://github.com/acme/shop/pull/7"
    assert stub.calls() == [("POST", f"{REPO}/pulls"), ("POST", f"{REPO}/pulls/7/requested_reviewers")]
    assert stub.body(0) == {"head": "feat/T-0001", "base": "main", "title": "T-0001: Greeting", "body": "desc"}
    assert stub.body(1) == {"reviewers": ["alice"]}
    headers = stub.requests[0].headers
    assert headers["Authorization"] == "Bearer secret-token"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"


def test_create_pr_survives_a_refused_review_request() -> None:
    stub = Stub()
    stub.on("POST", f"{REPO}/pulls", 201, pr(7))
    stub.on("POST", f"{REPO}/pulls/7/requested_reviewers", 422, {"message": "not a collaborator"})

    assert api(stub).create_mr("feat/T-0001", "main", "t", "d", "alice").iid == 7


def test_long_pr_body_is_truncated_to_the_github_limit() -> None:
    stub = Stub()
    stub.on("POST", f"{REPO}/pulls", 201, pr(7))

    api(stub).create_mr("feat/T-0001", "main", "t" * 300, "x" * 70000, "")

    body = stub.body(0)
    assert (len(body["title"]), len(body["body"])) == (256, 65536)
    assert body["body"].endswith("…")
    assert stub.calls() == [("POST", f"{REPO}/pulls")]  # no reviewer, no review request


@pytest.mark.parametrize(
    ("payload", "state", "merge_sha"),
    [
        (pr(7), "opened", ""),
        (pr(7, state="closed"), "closed", ""),
        (pr(7, state="closed", merged=True), "merged", SHA),
    ],
)
def test_get_pr_maps_states(payload: dict[str, Any], state: str, merge_sha: str) -> None:
    stub = Stub()
    stub.on("GET", f"{REPO}/pulls/7", 200, payload)

    mr = api(stub).get_mr(7)

    assert (mr.state, mr.merge_commit_sha) == (state, merge_sha)


def test_find_open_pr_filters_by_owner_and_branch() -> None:
    stub = Stub()
    stub.on("GET", f"{REPO}/pulls", 200, [pr(9)])

    found = api(stub).find_open_mr("feat/T-0001")

    assert found is not None and found.iid == 9
    assert dict(stub.requests[0].url.params) == {"head": "acme:feat/T-0001", "state": "open"}


def test_find_open_pr_returns_none_when_there_is_none() -> None:
    stub = Stub()
    stub.on("GET", f"{REPO}/pulls", 200, [])

    assert api(stub).find_open_mr("feat/T-0001") is None


def test_close_and_comment() -> None:
    stub = Stub()
    stub.on("PATCH", f"{REPO}/pulls/7", 200, pr(7, state="closed"))
    stub.on("POST", f"{REPO}/issues/7/comments", 201, {"id": 1})

    client = api(stub)
    client.close_mr(7)
    client.comment_mr(7, "@alice please look")

    assert stub.calls() == [("PATCH", f"{REPO}/pulls/7"), ("POST", f"{REPO}/issues/7/comments")]
    assert stub.body(0) == {"state": "closed"}
    assert stub.body(1) == {"body": f"@alice please look\n\n{AGENT_COMMENT_MARKER}"}


def test_every_pipeline_status_state_has_a_github_state() -> None:
    assert set(STATUS_STATE_MAP) == set(STATUS_STATES)
    assert set(STATUS_STATE_MAP.values()) <= {"pending", "success", "failure", "error"}


def test_status_maps_state_and_truncates_description() -> None:
    stub = Stub()
    stub.on("POST", f"{REPO}/statuses/{SHA}", 201, {})

    api(stub).set_status(SHA, "failed", "agentkit/gate", "y" * 200, ref="feat/T-0001", target_url="https://x/1")

    body = stub.body(0)
    assert (body["state"], body["context"], body["target_url"]) == ("failure", "agentkit/gate", "https://x/1")
    assert len(body["description"]) == 140


def test_running_status_is_pending_on_github() -> None:
    stub = Stub()
    stub.on("POST", f"{REPO}/statuses/{SHA}", 201, {})

    api(stub).set_status(SHA, "running", "agentkit/gate", "gate running")

    assert stub.body(0) == {"state": "pending", "context": "agentkit/gate", "description": "gate running"}


def test_unknown_status_state_is_rejected() -> None:
    with pytest.raises(ValueError, match="invalid commit status state"):
        api(Stub()).set_status(SHA, "weird", "agentkit/gate", "x")


def test_create_and_update_release() -> None:
    stub = Stub()
    stub.on("POST", f"{REPO}/releases", 201, {"id": 5})
    stub.on("GET", f"{REPO}/releases/tags/v1.0.0", 200, {"id": 5})
    stub.on("PATCH", f"{REPO}/releases/5", 200, {"id": 5})

    client = api(stub)
    client.create_release("v1.0.0", "Release 1.0.0", "notes")
    client.update_release("v1.0.0", "## Deploy report: staging")

    assert stub.calls() == [
        ("POST", f"{REPO}/releases"),
        ("GET", f"{REPO}/releases/tags/v1.0.0"),
        ("PATCH", f"{REPO}/releases/5"),
    ]
    assert stub.body(0) == {"tag_name": "v1.0.0", "name": "Release 1.0.0", "body": "notes"}
    assert stub.body(2) == {"body": "## Deploy report: staging"}


def test_rate_limit_with_retry_after_is_retried() -> None:
    stub = Stub()
    answers = iter(
        [
            httpx.Response(403, json={"message": "secondary rate limit"}, headers={"Retry-After": "2"}),
            httpx.Response(200, json=pr(7)),
        ]
    )
    stub.routes[("GET", f"{REPO}/pulls/7")] = lambda _request: next(answers)
    sleeps: list[float] = []

    assert api(stub, sleeps).get_mr(7).iid == 7
    assert sleeps == [2.0]


def test_long_rate_limit_wait_fails_instead_of_blocking() -> None:
    stub = Stub()
    stub.on("GET", f"{REPO}/pulls/7", 403, {"message": "rate limit"}, {"Retry-After": "3600"})
    sleeps: list[float] = []

    with pytest.raises(ForgeError) as excinfo:
        api(stub, sleeps).get_mr(7)

    assert excinfo.value.status == 403
    assert sleeps == []


def test_plain_forbidden_is_not_retried() -> None:
    stub = Stub()
    stub.on(
        "POST", f"{REPO}/issues/7/comments", 403, {"message": "Resource not accessible by personal access token"}
    )
    sleeps: list[float] = []

    with pytest.raises(ForgeError, match="Resource not accessible"):
        api(stub, sleeps).comment_mr(7, "x")

    assert (len(stub.requests), sleeps) == (1, [])


def test_missing_token_is_a_forge_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    with pytest.raises(ForgeError, match="GITHUB_TOKEN is not set"):
        HttpGitHub.from_env(section())


def test_api_base_for_github_com_and_enterprise_server() -> None:
    assert api_base(section()) == "https://api.github.com"
    assert api_base(section(host="github.example.com")) == "https://github.example.com/api/v3"


def test_enterprise_server_requests_go_to_its_api() -> None:
    stub = Stub()
    stub.on("GET", f"/api/v3{REPO}/pulls/7", 200, pr(7))

    api(stub, host="github.example.com").get_mr(7)

    assert str(stub.requests[0].url) == "https://github.example.com/api/v3/repos/acme/shop/pulls/7"


def test_github_info_links_and_wording() -> None:
    info = GitHubInfo(section(host="github.example.com"))

    assert info.project_url() == "https://github.example.com/acme/shop"
    assert (
        info.file_url("main", "backlog/T-0001.md")
        == "https://github.example.com/acme/shop/blob/main/backlog/T-0001.md"
    )
    assert info.branch_url("feat/T-0001") == "https://github.example.com/acme/shop/tree/feat/T-0001"
    assert (info.mr_term, info.mr_ref(12), info.git_username) == ("PR", "#12", "x-access-token")
    assert (info.token_env, info.human_reviewer) == ("GITHUB_TOKEN", "alice")
    assert info.describe() == (
        "GitHub API https://github.example.com/api/v3 repository=acme/shop; agent identity bot_user (acme-agent)"
    )


def _github_profile(profile_raw: dict[str, Any]) -> dict[str, Any]:
    raw = {k: v for k, v in profile_raw.items() if k != "gitlab"}
    return {
        **raw,
        "forge": "github",
        "github": {"repository": "acme/shop", "bot_username": "acme-agent", "human_reviewer": "alice"},
    }


def test_profile_selects_the_github_client(profile_raw: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    profile = parse_profile(_github_profile(profile_raw))

    assert isinstance(forge_info(profile), GitHubInfo)
    assert isinstance(http_forge(profile), HttpGitHub)
    dry = dry_run_forge(profile)
    assert isinstance(dry, DryRunForge)
    dry.close_mr(3)
    assert dry.calls == ["close #3"]


def _comment(number: int, body: str = "please fix", **extra: Any) -> dict[str, Any]:
    return {
        "id": number,
        "user": {"login": "alice"},
        "body": body,
        "created_at": "2026-12-17T10:00:00Z",
        **extra,
    }


def test_review_feedback_reads_reviews_inline_and_general_comments() -> None:
    stub = Stub()
    review = {"id": 1, "user": {"login": "alice"}, "submitted_at": "2026-12-17T11:00:00Z"}
    stub.on(
        "GET",
        f"{REPO}/pulls/7/reviews",
        200,
        [
            {**review, "state": "CHANGES_REQUESTED", "body": "Rename it"},
            {**review, "id": 2, "state": "APPROVED", "body": "LGTM"},
            {**review, "id": 3, "state": "CHANGES_REQUESTED", "body": ""},
            {**review, "id": 4, "state": "PENDING", "body": "draft", "submitted_at": None},
        ],
    )
    stub.on(
        "GET",
        f"{REPO}/pulls/7/comments",
        200,
        [
            _comment(1, path="src/a.py", line=12),
            _comment(5, path="src/b.py", line=None, original_line=3),
        ],
    )
    stub.on("GET", f"{REPO}/issues/7/comments", 200, [_comment(1), {**_comment(6), "user": None}])

    found = api(stub).review_feedback(7)

    assert [(f.id, f.author, f.path, f.line) for f in found] == [
        ("review:1", "alice", "", None),
        ("inline:1", "alice", "src/a.py", 12),
        ("inline:5", "alice", "src/b.py", 3),
        ("comment:1", "alice", "", None),
        ("comment:6", "", "", None),
    ]
    assert found[0].created_at == "2026-12-17T11:00:00Z"


def test_review_feedback_reads_every_page() -> None:
    stub = Stub()
    stub.on("GET", f"{REPO}/pulls/7/reviews", 200, [])
    stub.on("GET", f"{REPO}/pulls/7/comments", 200, [])

    def page(request: httpx.Request) -> httpx.Response:
        start = 100 * (int(request.url.params["page"]) - 1)
        return httpx.Response(200, json=[_comment(n) for n in range(start, min(start + 100, 130))])

    stub.routes[("GET", f"{REPO}/issues/7/comments")] = page

    assert len(api(stub).review_feedback(7)) == 130


def test_a_truncated_comment_keeps_the_agent_marker() -> None:
    body = mark_agent_comment("x" * 70000, 65536)

    assert len(body) == 65536
    assert is_agent_comment(body)
