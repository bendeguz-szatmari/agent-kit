"""Markdown backlog: parsing, validation and candidate selection (pure functions)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

TASK_ID_RE = re.compile(r"^T-\d{4,}$")
FILE_RE = re.compile(r"^(T-\d{4,})-[a-z0-9][a-z0-9-]*\.md$")
FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
STATUS_LINE_RE = re.compile(r"^status:\s*\S+.*$", re.MULTILINE)
MILESTONES_FILE = "MILESTONES.md"
SKIPPED_FILES = ("README.md", "task.md", MILESTONES_FILE)
MILESTONE_VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
MILESTONE_HEADING_RE = re.compile(r"^##\s+(.*?)\s*$")
EXIT_CRITERIA_RE = re.compile(r"^\**\s*exit criteria\s*:?\s*\**\s*:?\s*$", re.IGNORECASE)
BULLET_RE = re.compile(r"^\s*[-*]\s+(?:\[[ xX]\]\s+)?(.+?)\s*$")
DESIGN_DIR = "design"
# A file or folder under design/: plain segments (no hidden names, no `..`), an optional trailing slash.
DESIGN_PATH_RE = re.compile(r"^design(?:/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}){1,8}/?$")


class Status(StrEnum):
    IDEA = "idea"
    TODO = "todo"
    DONE = "done"
    DROPPED = "dropped"


class TaskType(StrEnum):
    FEATURE = "feature"
    INFRA = "infra"


class Task(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    title: str
    type: TaskType = TaskType.FEATURE
    status: Status
    priority: int = Field(ge=1)
    milestone: str | None = None
    depends_on: tuple[str, ...] = ()
    areas: tuple[str, ...] = ()
    design: tuple[str, ...] = ()
    file: str = ""
    body: str = ""

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not TASK_ID_RE.match(value):
            raise ValueError("id must look like T-0012")
        return value

    @field_validator("design")
    @classmethod
    def _design(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        bad = [path for path in value if not DESIGN_PATH_RE.match(path) or ".." in path.split("/")]
        if bad:
            raise ValueError(f"design entries must be paths under {DESIGN_DIR}/, e.g. design/T-0012/: {bad}")
        return tuple(path.rstrip("/") for path in value)

    @field_validator("milestone", mode="before")
    @classmethod
    def _milestone(cls, value: object) -> object:
        return None if value in (None, "") else str(value)

    @property
    def clarifications(self) -> str:
        match = re.search(r"^## Clarifications\s*\n(.*?)(?=^## |\Z)", self.body, re.MULTILINE | re.DOTALL)
        return match.group(1).strip() if match else ""


class Milestone(BaseModel):
    """One `## <version>: <goal>` section of backlog/MILESTONES.md."""

    model_config = ConfigDict(frozen=True)

    version: str
    goal: str
    exit_criteria: tuple[str, ...] = ()
    notes: str = ""

    @property
    def key(self) -> str:
        return milestone_key(self.version)


def milestone_key(milestone: str) -> str:
    """Normalized milestone/version (`v0.2.0` and `0.2.0` are the same milestone, as in releases)."""
    return milestone.strip().removeprefix("v")


class BacklogError(Exception):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = problems


def parse_task(filename: str, text: str) -> Task:
    match = FRONT_MATTER_RE.match(text)
    if not match:
        raise BacklogError([f"{filename}: missing --- front matter ---"])
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as exc:
        raise BacklogError([f"{filename}: invalid front matter YAML: {exc}"]) from exc
    if not isinstance(meta, dict):
        raise BacklogError([f"{filename}: front matter must be a mapping"])
    try:
        return Task.model_validate({**meta, "file": filename, "body": match.group(2)})
    except ValidationError as exc:
        problems = [f"{filename}: {'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
        raise BacklogError(problems) from exc


def parse_backlog(files: Mapping[str, str]) -> dict[str, Task]:
    """Parse and validate a whole backlog given {file name: content}. README.md, task.md and MILESTONES.md
    are not tasks; MILESTONES.md, when present, must list every task's milestone."""
    problems: list[str] = []
    tasks: dict[str, Task] = {}
    for filename in sorted(files):
        if filename in SKIPPED_FILES:
            continue
        name_match = FILE_RE.match(filename)
        if not name_match:
            problems.append(f"{filename}: file name must be T-<nnnn>-<slug>.md (lowercase slug)")
            continue
        try:
            task = parse_task(filename, files[filename])
        except BacklogError as exc:
            problems.extend(exc.problems)
            continue
        if task.id != name_match.group(1):
            problems.append(f"{filename}: id {task.id} does not match the file name")
        if task.id in tasks:
            problems.append(f"{filename}: duplicate id {task.id} (also in {tasks[task.id].file})")
            continue
        tasks[task.id] = task
    problems.extend(_dependency_problems(tasks))
    if MILESTONES_FILE in files:
        problems.extend(milestone_problems(files[MILESTONES_FILE], tasks))
    if problems:
        raise BacklogError(problems)
    return tasks


def _dependency_problems(tasks: Mapping[str, Task]) -> list[str]:
    problems = [
        f"{task.file}: depends_on unknown task {dep}"
        for task in tasks.values()
        for dep in task.depends_on
        if dep not in tasks
    ]
    cycle = find_cycle(tasks)
    if cycle:
        problems.append(f"dependency cycle: {' -> '.join(cycle)}")
    return problems


def design_problems(tasks: Mapping[str, Task], exists: Callable[[str], bool]) -> list[str]:
    """Design paths that tasks list but that do not exist (`exists` checks a repository-relative path)."""
    return [
        f"{task.file}: design path {path} does not exist"
        for task in sorted(tasks.values(), key=lambda t: t.id)
        for path in task.design
        if not exists(path)
    ]


def infra_task_problems(tasks: Mapping[str, Task]) -> list[str]:
    """Open `type: infra` tasks when deploy is off: there is no deployment code for them to change."""
    return [
        f"{task.file}: type infra needs deploy (the profile has no deploy section); drop it or make it a feature"
        for task in sorted(tasks.values(), key=lambda t: t.id)
        if task.type is TaskType.INFRA and task.status in (Status.IDEA, Status.TODO)
    ]


def parse_milestones(text: str) -> tuple[Milestone, ...]:
    """Every `## <version>: <goal>` section in file order (duplicates kept; see milestone_problems).

    Format: a `## 0.1.0: <one-line goal>` heading, then a line `Exit criteria:` followed by a bullet list,
    then optional free text until the next `## ` heading. Anything before the first heading is ignored.
    """
    return tuple(_milestone(heading, body) for heading, body in _sections(text))


def _sections(text: str) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        match = MILESTONE_HEADING_RE.match(line)
        if match:
            sections.append((match.group(1), []))
        elif sections:
            sections[-1][1].append(line)
    return sections


def _milestone(heading: str, body: list[str]) -> Milestone:
    version, _, goal = heading.partition(":")
    criteria, notes = _exit_criteria(body)
    return Milestone(version=version.strip(), goal=goal.strip(), exit_criteria=criteria, notes=notes)


def _exit_criteria(body: list[str]) -> tuple[tuple[str, ...], str]:
    start = next((i for i, line in enumerate(body) if EXIT_CRITERIA_RE.match(line.strip())), None)
    if start is None:
        return (), "\n".join(body).strip()
    criteria: list[str] = []
    end = start + 1
    for line in body[start + 1 :]:
        bullet = BULLET_RE.match(line)
        if bullet:
            criteria.append(bullet.group(1))
        elif line.strip():
            break
        end += 1
    notes = "\n".join([*body[:start], *body[end:]]).strip()
    return tuple(criteria), notes


def milestone_problems(text: str, tasks: Mapping[str, Task]) -> list[str]:
    """MILESTONES.md checks: heading format, unique versions, and every task milestone listed."""
    parsed = parse_milestones(text)
    problems = [
        f"{MILESTONES_FILE}: heading `## {m.version}: {m.goal}` must be `## <version>: <goal>` with a "
        "version like 0.1.0"
        for m in parsed
        if not MILESTONE_VERSION_RE.match(m.version) or not m.goal
    ]
    seen: set[str] = set()
    for milestone in parsed:
        if milestone.key in seen:
            problems.append(f"{MILESTONES_FILE}: duplicate milestone {milestone.version}")
        seen.add(milestone.key)
    problems.extend(
        f"{task.file}: milestone {task.milestone} is not listed in {MILESTONES_FILE}"
        for task in sorted(tasks.values(), key=lambda t: t.id)
        if task.milestone and milestone_key(task.milestone) not in seen
    )
    return problems


def select_promotions(
    tasks: Mapping[str, Task], targets: Iterable[str]
) -> tuple[tuple[Task, ...], tuple[Task, ...], tuple[str, ...]]:
    """(idea tasks to promote, explicitly named non-idea tasks refused, unknown targets) for `agentctl promote`.

    A target is a task ID or a milestone; a milestone selects all of its `idea` tasks.
    """
    promote: dict[str, Task] = {}
    refused: dict[str, Task] = {}
    unknown: list[str] = []
    for target in targets:
        if TASK_ID_RE.match(target):
            task = tasks.get(target)
            if task is None:
                unknown.append(target)
            elif task.status is Status.IDEA:
                promote.setdefault(task.id, task)
            else:
                refused.setdefault(task.id, task)
            continue
        members = sorted(
            (t for t in tasks.values() if t.milestone and milestone_key(t.milestone) == milestone_key(target)),
            key=lambda t: t.id,
        )
        if not members:
            unknown.append(target)
        for task in members:
            if task.status is Status.IDEA:
                promote.setdefault(task.id, task)
    return tuple(promote.values()), tuple(refused.values()), tuple(unknown)


def find_cycle(tasks: Mapping[str, Task]) -> list[str]:
    """Return one dependency cycle as a list of IDs (first == last), or [] if acyclic."""
    white, grey, black = 0, 1, 2
    color = dict.fromkeys(tasks, white)
    stack: list[str] = []

    def visit(node: str) -> list[str]:
        color[node] = grey
        stack.append(node)
        for dep in tasks[node].depends_on:
            if dep not in tasks:
                continue
            if color[dep] == grey:
                return [*stack[stack.index(dep) :], dep]
            if color[dep] == white:
                found = visit(dep)
                if found:
                    return found
        stack.pop()
        color[node] = black
        return []

    for task_id in sorted(tasks):
        if color[task_id] == white:
            found = visit(task_id)
            if found:
                return found
    return []


def read_backlog_dir(directory: Path) -> dict[str, str]:
    if not directory.is_dir():
        return {}
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(directory.glob("*.md"))}


def load_backlog(directory: Path) -> dict[str, Task]:
    """Parse the backlog folder; design paths are checked against the project root (its parent)."""
    tasks = parse_backlog(read_backlog_dir(directory))
    problems = design_problems(tasks, lambda path: (directory.parent / path).exists())
    if problems:
        raise BacklogError(problems)
    return tasks


def open_dependencies(task: Task, tasks: Mapping[str, Task]) -> tuple[str, ...]:
    """The tasks in `depends_on` that are not done yet."""
    return tuple(d for d in task.depends_on if d not in tasks or tasks[d].status is not Status.DONE)


def waiting_text(task: Task, tasks: Mapping[str, Task]) -> str:
    """ "waiting for T-0005, T-0006 (dropped)", or '' when no dependency is open. A dropped one never gets done:
    the human has to take it out of `depends_on`."""
    names = [
        f"{d} (dropped)" if d in tasks and tasks[d].status is Status.DROPPED else d
        for d in open_dependencies(task, tasks)
    ]
    return f"waiting for {', '.join(names)}" if names else ""


def select_candidates(tasks: Mapping[str, Task], in_pipeline: Iterable[str]) -> list[Task]:
    """Eligible tasks: status todo, all dependencies done, not already in the pipeline; by priority, ID."""
    busy = set(in_pipeline)
    eligible = [
        task
        for task in tasks.values()
        if task.status is Status.TODO and task.id not in busy and not open_dependencies(task, tasks)
    ]
    return sorted(eligible, key=lambda t: (t.priority, t.id))


def milestone_complete(tasks: Mapping[str, Task], milestone: str) -> bool:
    members = [t for t in tasks.values() if t.milestone == milestone and t.status is not Status.DROPPED]
    return bool(members) and all(t.status is Status.DONE for t in members)


def milestones(tasks: Mapping[str, Task]) -> list[str]:
    return sorted({t.milestone for t in tasks.values() if t.milestone})


def with_status(text: str, status: Status) -> str:
    """Return the task file text with its front-matter status replaced (input unchanged)."""
    match = FRONT_MATTER_RE.match(text)
    if not match:
        raise BacklogError(["missing front matter"])
    front = match.group(1)
    new_front, count = STATUS_LINE_RE.subn(f"status: {status.value}", front, count=1)
    if count == 0:
        new_front = f"{front}\nstatus: {status.value}"
    return f"---\n{new_front}\n---\n{match.group(2)}"


def next_task_id(existing: Iterable[str]) -> str:
    numbers = [int(i.split("-")[1]) for i in existing if TASK_ID_RE.match(i)]
    return f"T-{(max(numbers) + 1) if numbers else 1:04d}"


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return (slug[:48].rstrip("-")) or "task"
