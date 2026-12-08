"""Eval task files (M8b): ``.agents/evals/tasks.yaml`` is validated strictly."""

from __future__ import annotations

import pytest

from rezerv_agents.evals.tasks import EvalTaskError, parse_eval_tasks

BASE = "3f2a9c1"
FIX = "9c1d0b4e"


def one(**fields: object) -> str:
    data = {"id": "midnight", "title": "T", "type": "bug", "description": "D", "base": BASE, "fix": FIX}
    data.update(fields)
    body = "".join(f"    {k}: {v}\n" for k, v in data.items() if v is not None)
    return "tasks:\n  - " + body.lstrip()


def test_a_valid_task() -> None:
    (task,) = parse_eval_tasks(one()).tasks
    assert (task.id, task.type, task.base, task.fix) == ("midnight", "bug", BASE, FIX)
    converted = task.to_task("the description")
    assert (converted.title, converted.task_type, converted.source) == ("T", "bug", "eval:midnight")


def test_task_file_instead_of_description() -> None:
    (task,) = parse_eval_tasks(one(description=None, task_file="tasks/midnight.md")).tasks
    assert task.task_file_path == ".agents/evals/tasks/midnight.md"


def test_an_empty_file_has_no_tasks() -> None:
    assert parse_eval_tasks("").tasks == []
    assert parse_eval_tasks("tasks: []").tasks == []


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (one(description=None), "exactly one of description or task_file"),
        (one(task_file="x.md"), "exactly one of description or task_file"),
        (one(description=None, task_file="../../secrets.md"), "relative path inside"),
        (one(description=None, task_file="/etc/passwd"), "relative path inside"),
        (one(id="Midnight Bug"), "id"),
        (one(base="main"), "base"),
        (one(base="--upload-pack=x"), "base"),
        (one(fix=BASE), "different commits"),
        (one(type="epic"), "type"),
        (one(owner="bob"), "Extra inputs"),
        (one() + one().replace("tasks:\n", ""), "duplicate task id"),
        ("- just a list", "top level must be a mapping"),
        ("tasks: [", "invalid YAML"),
    ],
)
def test_invalid_task_files_are_refused(text: str, message: str) -> None:
    with pytest.raises(EvalTaskError, match=message):
        parse_eval_tasks(text)
