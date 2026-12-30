"""Merge request descriptions rendered from the spec files on the task branch."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Literal

SECTION_MAX = 6000
CHECKLIST_MAX = 20000
HEADING_UP_RE = re.compile(r"^#(#+ )", re.MULTILINE)
MAX_LISTED_PATHS = 50
MAX_INLINE_PATHS = 3
MAX_SCREENSHOTS = 20
SCREENSHOT_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
FRONT_MATTER_RE = re.compile(r"\A\s*---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
SUMMARY_RE = re.compile(r"^summary:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
GOAL_RE = re.compile(r"^## +Goal[ \t]*\n(.*?)(?=^##? |\Z)", re.MULTILINE | re.DOTALL | re.IGNORECASE)
TITLE_RE = re.compile(r"^title:[ \t]*(.*?)[ \t]*$", re.MULTILINE)
MR_FILE = "merge-request.md"  # the MR's title and text, written by an agent when the repository has guidelines
# GitLab runs lines like `/merge` in a description as commands; only harmless ones may come from an agent.
QUICK_ACTION_RE = re.compile(r"^([ \t]*)/(?!(?:label|milestone|cc)\b)(?=[a-z_]+(?:[ \t]|$))", re.MULTILINE)
SENTENCE_RE = re.compile(r".+?[.!?](?=\s|\Z)")
SpecReader = Callable[[str], str | None]  # spec file name -> content (from `git show`), None if missing
GATE_BANNER = (
    "> ℹ️ The test gate ran on the agent runner (the same OS user that runs the agents), so its commit status "
    "is runner-reported and advisory. Review the diff itself, especially build and test configuration."
)


def _clean(content: str | None) -> str:
    text = (content or "").strip()
    text = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL)
    return text if len(text) <= SECTION_MAX else text[:SECTION_MAX] + "\n\n…(truncated)"


def build_config_section(paths: Sequence[str]) -> list[str]:
    """Markdown lines listing changed build/test configuration paths (nothing when there are none)."""
    if not paths:
        return []
    listed = [f"- `{p}`" for p in paths[:MAX_LISTED_PATHS]]
    more = [f"- …and {len(paths) - MAX_LISTED_PATHS} more"] if len(paths) > MAX_LISTED_PATHS else []
    return [
        "## ⚠️ Build/test configuration changed",
        "",
        "These files decide what the gate and the build run. Check them before trusting the gate result:",
        "",
        *listed,
        *more,
        "",
    ]


Link = tuple[str, str]  # (repository path, URL); URL "" = only in the admin repo, "![...](...)" = uploaded


def _link_line(path: str, url: str) -> str:
    if not url:
        return f"- `{path}` (in the admin repo)"
    if url.startswith("!["):
        return f"- `{path}`\n\n  {url}"
    return f"- [{path}]({url})"


def design_section(design: Sequence[Link], screenshots: Sequence[Link]) -> list[str]:
    """Markdown lines putting the task's design material next to QA's screenshots (nothing when both are
    empty). Looks are not part of the QA verdict: this is for the human to compare."""
    if not design and not screenshots:
        return []
    lines = [
        "## Design check",
        "",
        "Compare the screenshots with the design material; QA does not judge looks.",
        "",
    ]
    if design:
        lines += ["Design material:", "", *(_link_line(path, url) for path, url in design), ""]
    if screenshots:
        shown = screenshots[:MAX_SCREENSHOTS]
        more = [f"- …and {len(screenshots) - MAX_SCREENSHOTS} more"] if len(screenshots) > MAX_SCREENSHOTS else []
        lines += ["Screenshots from QA:", "", *(_link_line(path, url) for path, url in shown), *more, ""]
    return lines


def is_screenshot(name: str) -> bool:
    return name.lower().endswith(SCREENSHOT_SUFFIXES)


def task_mr_description(
    read: SpecReader,
    task_id: str,
    gate_summary: str,
    backlog_url: str,
    reviewer: str,
    build_config: Sequence[str] = (),
    design: Sequence[Link] = (),
    screenshots: Sequence[Link] = (),
) -> str:
    parts = [f"Task **{task_id}** · backlog file: {backlog_url}", "", GATE_BANNER, ""]
    parts += build_config_section(build_config)
    infra_notes = _clean(read("infra-notes.md"))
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
    infra_request = _clean(read("infra-request.md"))
    if infra_request and not infra_notes:
        parts += [
            "## Deployment changes deferred",
            "",
            "This task needs deployment changes, but the deployment code does not exist yet, so the infra step "
            "was skipped. `agentctl infra-bootstrap` covers this request when you run it.",
            "",
            infra_request,
            "",
        ]
    for title, name in (
        ("Story", "story.md"),
        ("Acceptance criteria", "acceptance.md"),
        ("QA report", "qa-report.md"),
    ):
        body = _clean(read(name))
        if body:
            parts += [f"## {title}", "", body, ""]
    parts += design_section(design, screenshots)
    parts += ["## Test gate", "", f"`{gate_summary}`", "", f"/cc @{reviewer}" if reviewer else ""]
    return "\n".join(parts).strip() + "\n"


def story_summary(story: str | None) -> str:
    """The po's one-line `summary` from the story's front matter ('' when missing or left as the template's
    placeholder). Not parsed as YAML: a stray colon or quote in the sentence must not lose it."""
    return _front_matter_line(story, SUMMARY_RE)


def _front_matter_line(content: str | None, pattern: re.Pattern[str]) -> str:
    front = FRONT_MATTER_RE.match((content or "").replace("\r\n", "\n"))
    line = pattern.search(front.group(1)) if front else None
    text = line.group(1) if line else ""
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        quote = text[0]
        text = text[1:-1].replace('\\"' if quote == '"' else "''", quote).strip()
    return "" if text.startswith("<") and text.endswith(">") else text


def story_goal(story: str | None) -> str:
    """The text under the story's `## Goal` heading ('' when missing)."""
    found = GOAL_RE.search(_clean((story or "").replace("\r\n", "\n")))
    return found.group(1).strip() if found else ""


def _first_sentence(text: str) -> str:
    flat = " ".join(text.split("\n\n", 1)[0].split())
    sentence = SENTENCE_RE.match(flat)
    return sentence.group(0) if sentence else flat


def _warning_lines(read: SpecReader, task_id: str, build_config: Sequence[str]) -> list[str]:
    """What the human must know before merging, one line each (the full description has whole sections)."""
    lines = []
    if build_config:
        listed = ", ".join(f"`{p}`" for p in build_config[:MAX_INLINE_PATHS])
        hidden = len(build_config) - MAX_INLINE_PATHS
        more = f" and {hidden} more" if hidden > 0 else ""
        lines.append(f"⚠️ Build/test configuration changed: check {listed}{more} before trusting the gate result.")
    if _clean(read("infra-notes.md")):
        lines.append(
            f"⚠️ Deployment changes: read `specs/{task_id}/infra-notes.md` before merging (secrets, provisioning)."
        )
    elif _clean(read("infra-request.md")):
        lines.append(f"Deployment changes deferred: see `specs/{task_id}/infra-request.md`.")
    return lines


def short_task_mr_description(
    level: Literal["summary", "goal"],
    read: SpecReader,
    task_id: str,
    title: str,
    build_config: Sequence[str] = (),
) -> str:
    """`workflow.mr_description` below `full`: the summary line or the Goal section, plus warning lines."""
    story = read("story.md")
    summary, goal = story_summary(story), story_goal(story)
    text = summary or _first_sentence(goal) or title
    if level == "goal" and goal:
        text = f"## Goal\n\n{goal}"
    return "\n\n".join([text, *_warning_lines(read, task_id, build_config)]) + "\n"


def guideline_mr(read: SpecReader, task_id: str, build_config: Sequence[str] = ()) -> tuple[str, str] | None:
    """(title, description) from the agent's merge-request.md, which follows the repository's own guidelines, plus
    the warning lines and the task ID when the text doesn't name it. None without a usable file; the title is ''
    when only that is missing."""
    content = (read(MR_FILE) or "").replace("\r\n", "\n")
    body = FRONT_MATTER_RE.sub("", content, count=1).strip()
    if not body or (body.startswith("<") and body.endswith(">") and "remove these hints" in body):
        return None
    title = _front_matter_line(content, TITLE_RE)
    parts = [QUICK_ACTION_RE.sub(r"\1\/", body), *_warning_lines(read, task_id, build_config)]
    if task_id not in title and task_id not in body:
        parts.append(f"Task: {task_id}")
    return title, "\n\n".join(parts) + "\n"


def release_mr_description(
    notes_text: str | None,
    version: str,
    tasks: list[str],
    build_config: Sequence[str] = (),
    staging_checklist: str = "",
) -> str:
    notes = _clean(notes_text) or "(release-manager wrote no notes)"
    listing = "\n".join(f"- {t}" for t in tasks)
    config = "\n".join(build_config_section(build_config))
    config = f"{config}\n" if config else ""
    checklist = staging_checklist.strip()
    if len(checklist) > CHECKLIST_MAX:
        checklist = checklist[:CHECKLIST_MAX] + f"\n\n…(truncated: run `agentctl report {version}`)"
    checklist = HEADING_UP_RE.sub(r"\1", checklist)  # one level up: it sits under the description's `##`
    checklist = "\n" + checklist + "\n" if checklist else ""
    return (
        f"Release **{version}**\n\n{GATE_BANNER}\n\n{config}## Release notes\n\n{notes}\n\n## Tasks\n\n{listing}\n"
        f"{checklist}"
    )
