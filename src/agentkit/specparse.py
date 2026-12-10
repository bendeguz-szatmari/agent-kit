"""Tolerant parsers for the spec files the agents write (pure functions, no LLM).

- acceptance.md: criteria `AC-n` as headings (`## AC-1: name`), bullets (`- AC-1: text`, `- **AC-1** text`)
  or table rows (`| AC-1 | text |`).
- qa-report.md: first line `PASS`/`FAIL` (the verdict); a per-criterion result from the results table,
  from `AC-n: pass` style lines, or from a `### AC-n` heading under `## Failures`.
- infra-notes.md: secrets to set and provisioning hints for the "Deployment changes" list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

AC_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*|[-*+]\s*(?:\[[ xX]\]\s*)?|\d+[.)]\s*|\|\s*)?[*_`]*(AC-\d+)\b[*_`]*\s*[:.)|–—-]*\s*(.*)$"
)
AC_ANY_RE = re.compile(r"\bAC-(\d+)\b")
MARKUP_RE = re.compile(r"\*\*|__|`")
GWT_RE = re.compile(r"^\s*[-*]?\s*\**(given|when|then|and)\**\b", re.IGNORECASE)
FAIL_RE = re.compile(r"\bfail(?:ed|s|ing|ure)?\b|❌|✗", re.IGNORECASE)
PASS_RE = re.compile(r"\bpass(?:ed|es)?\b|\bok\b|checked manually|\bmanual(?:ly)?\b|✅|✓", re.IGNORECASE)
HEADING_RE = re.compile(r"^(#{1,6})\s*(.*?)\s*$")
TEXT_MAX = 160


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    MISSING = "MISSING"


class Result(StrEnum):
    PASS = "PASS"
    PASS_BY_VERDICT = "PASS (overall verdict only)"
    FAIL = "FAIL"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Criterion:
    id: str
    text: str


@dataclass(frozen=True)
class CriterionResult:
    id: str
    text: str
    result: Result


def read_verdict(text: str | None) -> Verdict:
    """The QA verdict: the report's first non-empty line must start with PASS or FAIL."""
    lines = (text or "").lstrip().splitlines()
    first = lines[0].strip().upper() if lines else ""
    if first.startswith("PASS"):
        return Verdict.PASS
    if first.startswith("FAIL"):
        return Verdict.FAIL
    return Verdict.MISSING


def _clean(text: str) -> str:
    cleaned = MARKUP_RE.sub("", text).strip().strip("|").strip()
    cleaned = re.sub(r"\s*\|\s*", " · ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned if len(cleaned) <= TEXT_MAX else cleaned[: TEXT_MAX - 1].rstrip() + "…"


def _following_text(lines: list[str], start: int) -> str:
    """First meaningful line after a criterion heading: a Given/When/Then summary, or the next line."""
    parts: list[str] = []
    for line in lines[start + 1 :]:
        if HEADING_RE.match(line) or AC_ANY_RE.search(line):
            break
        if GWT_RE.match(line):
            parts.append(_clean(re.sub(r"^\s*[-*]\s*", "", line)))
        elif line.strip() and not parts:
            return _clean(re.sub(r"^\s*[-*]\s*", "", line))
    return _clean(" ".join(parts))


def parse_acceptance(text: str | None) -> tuple[Criterion, ...]:
    """Criteria in file order, first occurrence of each ID wins; text is one line."""
    lines = (text or "").splitlines()
    found: dict[str, Criterion] = {}
    for index, line in enumerate(lines):
        match = AC_LINE_RE.match(line)
        if match is None or match.group(1) in found:
            continue
        own = _clean(match.group(2))
        found[match.group(1)] = Criterion(match.group(1), own or _following_text(lines, index))
    return tuple(found.values())


def _keyword_result(text: str) -> Result | None:
    failed, passed = bool(FAIL_RE.search(text)), bool(PASS_RE.search(text))
    if failed and not passed:
        return Result.FAIL
    if passed and not failed:
        return Result.PASS
    return None


def _table_result(line: str, ac_id: str) -> Result | None:
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    if len(cells) < 2 or MARKUP_RE.sub("", cells[0]).strip() != ac_id:
        return None
    return _keyword_result(cells[1]) or _keyword_result(" ".join(cells[1:]))


def _failure_headings(lines: list[str]) -> set[str]:
    """AC IDs named in headings below a `Failures` heading."""
    ids: set[str] = set()
    in_failures, level = False, 0
    for line in lines:
        heading = HEADING_RE.match(line)
        if heading is None:
            continue
        depth, title = len(heading.group(1)), heading.group(2)
        if "failure" in title.lower() and not AC_ANY_RE.search(title):
            in_failures, level = True, depth
        elif in_failures and depth <= level:
            in_failures = False
        elif in_failures:
            ids.update(f"AC-{n}" for n in AC_ANY_RE.findall(title))
    return ids


def _explicit_result(lines: list[str], ac_id: str) -> Result | None:
    pattern = re.compile(rf"\b{re.escape(ac_id)}\b")
    mentions = [line for line in lines if pattern.search(line) and not HEADING_RE.match(line)]
    for line in mentions:
        if line.lstrip().startswith("|"):
            result = _table_result(line, ac_id)
            if result is not None:
                return result
    for line in mentions:
        if not line.lstrip().startswith("|") and len(AC_ANY_RE.findall(line)) == 1:
            result = _keyword_result(pattern.split(line, maxsplit=1)[1])
            if result is not None:
                return result
    return None


def qa_results(acceptance: tuple[Criterion, ...], report: str | None) -> tuple[CriterionResult, ...]:
    """A result per criterion. A criterion the report does not itemise gets PASS_BY_VERDICT under an overall
    PASS verdict (QA may write PASS only when every criterion passed, but nobody recorded this one), and
    unknown under FAIL or without a report. The report shows the difference to the human."""
    lines = (report or "").splitlines()
    verdict = read_verdict(report)
    failed_headings = _failure_headings(lines)
    results: list[CriterionResult] = []
    for criterion in acceptance:
        result = _explicit_result(lines, criterion.id)
        if result is None and criterion.id in failed_headings:
            result = Result.FAIL
        if result is None:
            result = Result.PASS_BY_VERDICT if verdict is Verdict.PASS else Result.UNKNOWN
        results.append(CriterionResult(criterion.id, criterion.text, result))
    return tuple(results)


def _section(text: str, keyword: str) -> list[str]:
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.startswith("#") and keyword in line.lower()),
        None,
    )
    if start is None:
        return []
    body: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("#"):
            break
        body.append(line)
    return body


def _secret_rows(lines: list[str]) -> list[str]:
    hints: list[str] = []
    for line in lines:
        cells = [MARKUP_RE.sub("", c).strip() for c in line.strip().strip("|").split("|")]
        if not line.lstrip().startswith("|") or len(cells) < 2 or set("".join(cells)) <= set("-: "):
            continue
        env, name = cells[0], cells[1]
        if not name or name.lower() in ("name", "none") or env.lower() == "environment":
            continue
        hints.append(f"set secret `{name}` for {env or 'every environment'}: `agentctl secrets set {env} {name}`")
    return hints


def deployment_hints(infra_notes: str | None) -> tuple[str, ...]:
    """New secrets and the provisioning hint from infra-notes.md, one line each."""
    text = infra_notes or ""
    if not text.strip():
        return ()
    hints = _secret_rows(_section(text, "secret"))
    provisioning = [_clean(line) for line in _section(text, "provision") if line.strip()]
    if provisioning:
        hints.append(f"provisioning: {' '.join(provisioning)[:TEXT_MAX]}")
    return tuple(hints) or ("deployment code changed (see infra-notes.md)",)
