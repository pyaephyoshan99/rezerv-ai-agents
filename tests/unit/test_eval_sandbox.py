"""Eval copies and grading (M8b): real git on a generated history of the sample repo; checks are faked."""

from __future__ import annotations

from pathlib import Path

import pytest

from rezerv_agents.config import Settings
from rezerv_agents.evals.grading import grade, hidden_tests
from rezerv_agents.evals.sandbox import (
    EvalSourceError,
    RuleSet,
    SourceRepo,
    prepare_source,
    rule_set_from_dir,
)
from rezerv_agents.evals.tasks import parse_eval_tasks
from tests.conftest import _git
from tests.unit.evals_fake import TASKS, EvalChecks, make_history
from tests.unit.test_pipeline import BASELINE, GREEN, SRC, STILL_FAILING, TEST_FILE

SETTINGS = Settings()


@pytest.fixture
def history(source_repo: Path) -> tuple[Path, str, str]:
    base, fix = make_history(source_repo)
    return source_repo, base, fix


async def copy_for(repo: Path, tmp_path: Path, rules: RuleSet | None = None) -> tuple[Path, SourceRepo]:
    source = SourceRepo(repo, SETTINGS.git)
    setup = await source.commit("main")
    (task,) = parse_eval_tasks((repo / TASKS).read_text()).tasks
    rules = rules or await source.rule_set(setup, "current")
    dest = await prepare_source(
        source=source,
        task=task,
        setup_commit=setup,
        base_branch="main",
        rules=rules,
        dest=tmp_path / "eval" / "source",
        git=SETTINGS.git,
    )
    return dest, source


# ---------------------------------------------------------------- reading the target repo


@pytest.mark.parametrize("ref", ["-x", "--upload-pack=evil", "main..HEAD", "a b", ""])
async def test_odd_refs_are_refused(history: tuple[Path, str, str], ref: str) -> None:
    with pytest.raises(EvalSourceError, match="invalid git ref"):
        await SourceRepo(history[0], SETTINGS.git).commit(ref)


async def test_unknown_commit(history: tuple[Path, str, str]) -> None:
    with pytest.raises(EvalSourceError, match="no commit"):
        await SourceRepo(history[0], SETTINGS.git).commit("0" * 40)


async def test_rule_sets_from_a_ref_and_a_folder(history: tuple[Path, str, str], tmp_path: Path) -> None:
    repo, _, _ = history
    source = SourceRepo(repo, SETTINGS.git)
    from_ref = await source.rule_set(await source.commit("main"), "main")
    assert sorted(from_ref.files) == ["general.md", "reservations.md"]
    folder = tmp_path / "rules-b"
    folder.mkdir()
    (folder / "general.md").write_text("## New\n- x\n- Status: active\n")
    (folder / "notes.txt").write_text("ignored")
    assert rule_set_from_dir(folder).files == {"general.md": "## New\n- x\n- Status: active\n"}
    with pytest.raises(EvalSourceError, match="invalid rule file name"):
        RuleSet(name="x", files={"../general.md": ""})


# ---------------------------------------------------------------- the copy a task runs on


async def test_the_copy_is_the_base_commit_plus_todays_setup(
    history: tuple[Path, str, str], tmp_path: Path
) -> None:
    repo, base, _ = history
    dest, _ = await copy_for(repo, tmp_path)
    assert _git(dest, "rev-parse", "HEAD~1").strip() == base
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert "AddDays" not in (dest / SRC).read_text()  # the fix is not there
    assert not (dest / TEST_FILE).exists()  # nor its test
    assert (dest / TASKS).exists()  # today's .agents/ (tasks.yaml did not exist at base)
    changed = _git(dest, "diff", "--name-only", "HEAD~1", "HEAD").split()
    assert changed
    assert all(path.startswith(".agents/") for path in changed)
    assert _git(dest, "remote") == ""  # nothing to push to
    assert _git(dest, "status", "--porcelain") == ""


async def test_the_rule_set_replaces_the_rules(history: tuple[Path, str, str], tmp_path: Path) -> None:
    repo, _, _ = history
    rules = RuleSet(name="only-general", files={"general.md": "## Only rule\n- x\n- Status: active\n"})
    dest, _ = await copy_for(repo, tmp_path, rules)
    assert sorted(p.name for p in (dest / ".agents" / "rules").iterdir()) == ["general.md"]
    assert "Only rule" in (dest / ".agents" / "rules" / "general.md").read_text()
    assert "rule set only-general" in _git(dest, "log", "-1", "--format=%s")


async def test_the_target_repo_is_not_changed(history: tuple[Path, str, str], tmp_path: Path) -> None:
    repo, _, _ = history
    head = _git(repo, "rev-parse", "HEAD")
    branches = _git(repo, "branch", "--list")
    await copy_for(repo, tmp_path)
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "branch", "--list") == branches
    assert _git(repo, "status", "--porcelain") == ""


async def test_an_existing_folder_is_refused(history: tuple[Path, str, str], tmp_path: Path) -> None:
    repo, _, _ = history
    await copy_for(repo, tmp_path)
    with pytest.raises(EvalSourceError, match="already exists"):
        await copy_for(repo, tmp_path)


# ---------------------------------------------------------------- grading


async def test_hidden_tests_are_the_fix_commits_test_files(history: tuple[Path, str, str]) -> None:
    repo, _, _ = history
    source = SourceRepo(repo, SETTINGS.git)
    (task,) = parse_eval_tasks((repo / TASKS).read_text()).tasks
    config = await source.config(await source.commit("main"))
    hidden = await hidden_tests(source, task, config)
    assert list(hidden) == [TEST_FILE]  # the source change is not a test
    assert hidden[TEST_FILE].endswith("// the fix's own version\n")


async def grade_copy(
    repo: Path, tmp_path: Path, checks: EvalChecks, hidden: dict[str, str] | None = None
) -> tuple[object, Path]:
    dest, source = await copy_for(repo, tmp_path)
    (dest / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
    (dest / TEST_FILE).write_text("// the agent's version\n")
    _git(dest, "add", "-A")
    _git(dest, "commit", "-q", "-m", "agent work")
    config = await source.config(await source.commit("main"))
    result = await grade(
        workspace=dest,
        hidden={TEST_FILE: "// hidden\n"} if hidden is None else hidden,
        config=config,
        settings=SETTINGS,
        checks_factory=checks,
        scratch=tmp_path / "scratch",
    )
    return result, dest


async def test_grading_adds_the_hidden_tests_to_a_copy(
    history: tuple[Path, str, str], tmp_path: Path
) -> None:
    checks = EvalChecks(pipeline=[], grading=[GREEN])
    result, dest = await grade_copy(history[0], tmp_path, checks)
    assert result.passed  # type: ignore[attr-defined]
    assert checks.seen_hidden == ["// hidden\n"]  # replaced the agent's file of the same path
    assert (dest / TEST_FILE).read_text() == "// the agent's version\n"  # the workspace is untouched
    assert not checks.grading_paths[0].exists()  # the grading copy is removed


async def test_grading_fails_when_hidden_tests_fail(history: tuple[Path, str, str], tmp_path: Path) -> None:
    result, _ = await grade_copy(history[0], tmp_path, EvalChecks(pipeline=[], grading=[STILL_FAILING]))
    assert not result.passed  # type: ignore[attr-defined]
    assert "MidnightTests.Booking_crossing_midnight_is_accepted" in result.reason  # type: ignore[attr-defined]


async def test_grading_fails_when_the_build_fails(history: tuple[Path, str, str], tmp_path: Path) -> None:
    checks = EvalChecks(pipeline=[], grading=[], grading_build_ok=False)
    result, _ = await grade_copy(history[0], tmp_path, checks)
    assert not result.passed  # type: ignore[attr-defined]
    assert result.reason == "build failed with the hidden tests"  # type: ignore[attr-defined]


async def test_grading_without_hidden_tests_says_so(history: tuple[Path, str, str], tmp_path: Path) -> None:
    result, _ = await grade_copy(history[0], tmp_path, EvalChecks(pipeline=[], grading=[BASELINE]), hidden={})
    assert result.passed  # type: ignore[attr-defined]
    assert "no hidden tests" in result.reason  # type: ignore[attr-defined]


async def test_hidden_test_paths_cannot_escape_the_copy(
    history: tuple[Path, str, str], tmp_path: Path
) -> None:
    from rezerv_agents.policy import PathEscapeError

    with pytest.raises(PathEscapeError):
        await grade_copy(
            history[0], tmp_path, EvalChecks(pipeline=[], grading=[GREEN]), hidden={"../x.cs": "x"}
        )
    assert not (tmp_path / "scratch" / "x.cs").exists()
