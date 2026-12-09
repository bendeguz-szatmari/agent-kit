"""Merge request descriptions rendered from the spec files on the task branch."""

from __future__ import annotations

import re
from pathlib import Path

SECTION_MAX = 6000


def _read(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    text = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)
    return text if len(text) <= SECTION_MAX else text[:SECTION_MAX] + "\n\n…(truncated)"


def task_mr_description(spec_dir: Path, task_id: str, gate_summary: str, backlog_url: str, reviewer: str) -> str:
    parts = [f"Task **{task_id}** · backlog file: {backlog_url}", ""]
    infra_notes = _read(spec_dir / "infra-notes.md")
    if infra_notes:
        parts += [
            "## ⚠️ Deployment changes, action needed",
            "",
            "Read before merging: new secrets must be set with `agentctl secrets set`, and provisioning may "
            "need to be re-run (`agentctl provision <env>`).",
            "",
            infra_notes,
            "",
        ]
    for title, name in (
        ("Story", "story.md"),
        ("Acceptance criteria", "acceptance.md"),
        ("QA report", "qa-report.md"),
    ):
        body = _read(spec_dir / name)
        if body:
            parts += [f"## {title}", "", body, ""]
    parts += ["## Test gate", "", f"`{gate_summary}`", "", f"/cc @{reviewer}" if reviewer else ""]
    return "\n".join(parts).strip() + "\n"


def release_mr_description(notes_file: Path, version: str, tasks: list[str]) -> str:
    notes = _read(notes_file) or "(release-manager wrote no notes)"
    listing = "\n".join(f"- {t}" for t in tasks)
    return f"Release **{version}**\n\n## Release notes\n\n{notes}\n\n## Tasks\n\n{listing}\n"
