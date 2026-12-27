"""Review feedback: GitLab parsing, whose comments count, the spec file, and the pipeline state."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from agentkit import db
from agentkit.forge import ReviewFeedback
from agentkit.forge.base import mark_agent_comment
from agentkit.forge.gitlab import HttpGitLab
from agentkit.profile import GitLabSection
from agentkit.reviewfeedback import feedback_markdown, from_reviewer

NOW = "2026-12-17T10:00:00+00:00"


def item(number: int, author: str = "alice", body: str = "fix it", at: str = NOW, **extra: Any) -> ReviewFeedback:
    return ReviewFeedback(f"note:{number}", author, body, at, **extra)


def test_gitlab_feedback_skips_system_notes_and_resolved_threads() -> None:
    base = {"author": {"username": "alice"}, "body": "x", "created_at": "2026-12-17T10:00:00.000Z"}
    discussions = [
        {"notes": [{**base, "id": 1, "system": True}]},
        {"notes": [{**base, "id": 2, "system": False}]},
        {"notes": [{**base, "id": 3, "resolvable": True, "resolved": True}]},
        {
            "notes": [
                {
                    **base,
                    "id": 4,
                    "resolvable": True,
                    "resolved": False,
                    "position": {"new_path": "src/a.py", "new_line": 9},
                }
            ]
        },
    ]
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=discussions if request.url.params["page"] == "1" else [])

    section = GitLabSection.model_validate(
        {
            "offering": "gitlab.com",
            "host": "gitlab.com",
            "tier": "premium",
            "auth_mode": "project_token",
            "project_path": "group/demo",
            "human_reviewer": "alice",
        }
    )
    client = httpx.Client(base_url="https://gitlab.com/api/v4", transport=httpx.MockTransport(handle))

    found = HttpGitLab(section=section, token="t", _client=client).review_feedback(7)

    assert [(f.id, f.path, f.line) for f in found] == [("note:2", "", None), ("note:4", "src/a.py", 9)]
    assert paths[0].endswith("/merge_requests/7/discussions")


def test_only_the_reviewers_own_words_count_oldest_first() -> None:
    items = [
        item(1, at="2026-12-17T12:00:00Z", author="Alice"),
        item(2, at="2026-12-17T11:00:00.000Z"),
        item(3, author="mallory"),
        item(4, body=mark_agent_comment("@alice done", 1000)),
        item(5, body="  "),
    ]

    assert [i.id for i in from_reviewer(items, "alice")] == ["note:2", "note:1"]


def test_feedback_file_quotes_each_comment_with_its_place() -> None:
    text = feedback_markdown(
        "T-0001", "!7", [item(1, path="src/a.py", line=9, body="one\n\n# two"), item(2, body="general")]
    )

    assert "## R-1: `src/a.py`, line 9\n\n> one\n>\n> # two\n" in text
    assert "## R-2: general\n\n> general\n" in text


def test_an_existing_database_gets_the_feedback_table(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "p.db")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:1])
        db.migrate(conn)
    row = db.save_task(conn, db.TaskRow("T-0001", "review", NOW, NOW, qa_round=2, mr_iid=7))

    assert db.migrate(conn) == len(db.MIGRATIONS)

    db.start_review_round(conn, row.id, ["note:1", "note:2"], "developing", NOW)
    task = db.get_task(conn, row.id)
    assert task is not None and (task.step, task.qa_round, task.mr_iid) == ("developing", 0, 7)
    assert db.handled_feedback(conn, row.id) == {"note:1", "note:2"}
    assert db.feedback_awaits_reply(conn, row.id)
    db.mark_feedback_replied(conn, row.id, NOW)
    assert not db.feedback_awaits_reply(conn, row.id)


def test_a_review_round_is_recorded_completely_or_not_at_all(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "p.db")
    db.save_task(conn, db.TaskRow("T-0001", "review", NOW, NOW, mr_iid=7))

    with pytest.raises(db.sqlite3.IntegrityError):
        db.start_review_round(conn, "T-0001", ["note:1", "note:1"], "developing", NOW)

    task = db.get_task(conn, "T-0001")
    assert task is not None and task.step == "review"
    assert db.handled_feedback(conn, "T-0001") == set()
