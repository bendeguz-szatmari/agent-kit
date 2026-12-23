"""HttpGitLab against a tiny local HTTP stub: proves the REST URLs, params and bodies the orchestrator uses."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from agentkit.forge.gitlab import HttpGitLab
from agentkit.profile import GitLabSection

pytestmark = pytest.mark.e2e

PROJECT = "/api/v4/projects/group%2Fdemo"
SHA = "a" * 40


@dataclass(frozen=True)
class Call:
    method: str
    path: str
    token: str
    body: dict[str, Any] | None


@dataclass
class Recorder:
    calls: list[Call] = field(default_factory=list)


def _handler(recorder: Recorder) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, payload: Any, status: int = 200) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _record(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            recorder.calls.append(Call(self.command, self.path, self.headers.get("PRIVATE-TOKEN", ""), body))

        def do_GET(self) -> None:
            self._record()
            if self.path.startswith("/api/v4/users?"):
                self._reply([{"id": 42, "username": "alice"}])
            elif self.path.startswith(f"{PROJECT}/merge_requests/7"):
                self._reply({"iid": 7, "web_url": "http://x/7", "state": "merged", "merge_commit_sha": SHA})
            else:
                self._reply({"message": "404 Not Found"}, 404)

        def do_POST(self) -> None:
            self._record()
            if self.path == f"{PROJECT}/merge_requests":
                self._reply(
                    {"iid": 7, "web_url": "http://x/7", "state": "opened", "source_branch": "feat/T-0001"}, 201
                )
            else:
                self._reply({"id": 1}, 201)

        def log_message(self, format: str, *args: Any) -> None:
            return None

    return Handler


@pytest.fixture
def stub() -> Iterator[tuple[Recorder, int]]:
    recorder = Recorder()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(recorder))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield recorder, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


def test_http_gitlab_statuses_merge_requests_and_notes(stub: tuple[Recorder, int]) -> None:
    # Arrange
    recorder, port = stub
    section = GitLabSection.model_validate(
        {
            "offering": "self-managed",
            "host": f"127.0.0.1:{port}",
            "api_protocol": "http",
            "auth_mode": "project_token",
            "project_path": "group/demo",
            "human_reviewer": "alice",
        }
    )
    api = HttpGitLab(section=section, token="secret-token")

    # Act
    api.set_status(SHA, "success", "agentkit/gate", "lint ✓ unit ✓", ref="feat/T-0001")
    mr = api.create_mr("feat/T-0001", "main", "T-0001: Greeting", "desc", "alice")
    api.comment_mr(mr.iid, "@alice please look")
    merged = api.get_mr(7)

    # Assert
    assert [(c.method, c.path) for c in recorder.calls] == [
        ("POST", f"{PROJECT}/statuses/{SHA}"),
        ("GET", "/api/v4/users?username=alice"),
        ("POST", f"{PROJECT}/merge_requests"),
        ("POST", f"{PROJECT}/merge_requests/7/notes"),
        ("GET", f"{PROJECT}/merge_requests/7"),
    ]
    assert {c.token for c in recorder.calls} == {"secret-token"}
    assert recorder.calls[0].body == {
        "state": "success",
        "name": "agentkit/gate",
        "description": "lint ✓ unit ✓",
        "ref": "feat/T-0001",
    }
    mr_body = recorder.calls[2].body or {}
    assert mr_body["source_branch"] == "feat/T-0001"
    assert mr_body["target_branch"] == "main"
    assert mr_body["reviewer_ids"] == [42]
    assert recorder.calls[3].body == {"body": "@alice please look\n\n<!-- agent-kit -->"}
    assert (mr.iid, mr.state) == (7, "opened")
    assert (merged.state, merged.merge_commit_sha) == ("merged", SHA)
