"""Eval tasks: past solved tasks in a target repo's ``.agents/evals/tasks.yaml`` (BUILD_SPEC.md M8).

Each task names the commit before the fix (``base``) and the merged fix (``fix``). The agents work from
``base``; the fix commit's test files are the hidden check when the result is graded::

    tasks:
      - id: midnight-bookings        # unique; lowercase letters, digits, '-' or '_'
        title: Bookings crossing midnight fail
        type: bug                    # bug | feature | chore
        description: |               # or task_file: a path relative to .agents/evals/
          Editing a reservation from 23:00 to 01:00 throws "End must be after start".
        base: 3f2a9c1                # commit before the fix (7-40 hex characters)
        fix: 9c1d0b4                 # the fix commit

Unknown keys are rejected. The file is read from the repo's base branch (``git show``), like the rest of the
``.agents/`` setup the eval uses.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

from rezerv_agents.domain.task import Task

TASKS_PATH = ".agents/evals/tasks.yaml"
EVALS_DIR = ".agents/evals"
MAX_TASKS = 200

TaskId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
CommitSha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{7,40}$")]


class EvalTaskError(Exception):
    """``tasks.yaml`` is missing, unreadable or invalid."""


class EvalTask(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: TaskId
    title: str = Field(min_length=1, max_length=300)
    type: Literal["bug", "feature", "chore"]
    description: str | None = Field(default=None, min_length=1)
    task_file: str | None = None
    base: CommitSha
    fix: CommitSha

    @model_validator(mode="after")
    def _one_description(self) -> Self:
        if (self.description is None) == (self.task_file is None):
            raise ValueError("give exactly one of description or task_file")
        if self.task_file is not None:
            path = PurePosixPath(self.task_file)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise ValueError("task_file must be a relative path inside .agents/evals/")
        if self.base == self.fix:
            raise ValueError("base and fix must be different commits")
        return self

    @property
    def task_file_path(self) -> str | None:
        return f"{EVALS_DIR}/{PurePosixPath(self.task_file).as_posix()}" if self.task_file else None

    def to_task(self, description: str) -> Task:
        return Task(title=self.title, description=description, task_type=self.type, source=f"eval:{self.id}")


class EvalSuite(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tasks: list[EvalTask] = Field(default_factory=list, max_length=MAX_TASKS)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        seen: set[str] = set()
        for task in self.tasks:
            if task.id in seen:
                raise ValueError(f"duplicate task id: {task.id}")
            seen.add(task.id)
        return self


def parse_eval_tasks(text: str, *, source: str = TASKS_PATH) -> EvalSuite:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise EvalTaskError(f"{source}: invalid YAML ({exc})") from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise EvalTaskError(f"{source}: top level must be a mapping with a 'tasks' list")
    try:
        return EvalSuite.model_validate(data)
    except ValidationError as exc:
        raise EvalTaskError(f"{source}: invalid eval tasks\n{exc}") from exc
