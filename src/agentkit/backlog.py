"""Markdown backlog: parsing, validation and candidate selection (pure functions)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

TASK_ID_RE = re.compile(r"^T-\d{4,}$")
FILE_RE = re.compile(r"^(T-\d{4,})-[a-z0-9][a-z0-9-]*\.md$")
FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
STATUS_LINE_RE = re.compile(r"^status:\s*\S+.*$", re.MULTILINE)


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
    file: str = ""
    body: str = ""

    @field_validator("id")
    @classmethod
    def _id(cls, value: str) -> str:
        if not TASK_ID_RE.match(value):
            raise ValueError("id must look like T-0012")
        return value

    @field_validator("milestone", mode="before")
    @classmethod
    def _milestone(cls, value: object) -> object:
        return None if value in (None, "") else str(value)

    @property
    def clarifications(self) -> str:
        match = re.search(r"^## Clarifications\s*\n(.*?)(?=^## |\Z)", self.body, re.MULTILINE | re.DOTALL)
        return match.group(1).strip() if match else ""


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
    """Parse and validate a whole backlog given {file name: content}. README.md and task.md are skipped."""
    problems: list[str] = []
    tasks: dict[str, Task] = {}
    for filename in sorted(files):
        if filename in ("README.md", "task.md"):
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
    return parse_backlog(read_backlog_dir(directory))


def select_candidates(tasks: Mapping[str, Task], in_pipeline: Iterable[str]) -> list[Task]:
    """Eligible tasks: status todo, all dependencies done, not already in the pipeline; by priority, ID."""
    busy = set(in_pipeline)
    eligible = [
        task
        for task in tasks.values()
        if task.status is Status.TODO
        and task.id not in busy
        and all(dep in tasks and tasks[dep].status is Status.DONE for dep in task.depends_on)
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
