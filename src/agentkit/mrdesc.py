"""Merge request descriptions rendered from the spec files on the task branch."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence

SECTION_MAX = 6000
CHECKLIST_MAX = 20000
HEADING_UP_RE = re.compile(r"^#(#+ )", re.MULTILINE)
MAX_LISTED_PATHS = 50
MAX_SCREENSHOTS = 20
SCREENSHOT_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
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
