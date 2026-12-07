"""GitHub runs end to end (M5): clone -> plan -> tests -> code -> review -> push -> draft PR -> `/agent fix`
-> PR updated -> merged. A local bare repo stands in for GitHub's copy; ``FakeGitHubApi`` stands in for the
REST API. Agents are ``FakeRuntime``; build/test results are scripted (BUILD_SPEC.md sections 8.2, 15).
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from rezerv_agents.config import AgentRole, GitHubSettings, Settings
from rezerv_agents.db.store import RunStore
from rezerv_agents.domain.run import Run
from rezerv_agents.integrations.github import GitHubError, PullRequest, git_auth_env
from rezerv_agents.jobs import JobRunner
from rezerv_agents.pipeline import Cycle, GitHubApi, Services
from rezerv_agents.runtime.fake import FakeRuntime, ScriptedAttempt, ScriptedToolCall
from rezerv_agents.statemachine import RunState
from tests.conftest import _git
from tests.unit.test_pipeline import (
    APPROVE,
    BASELINE,
    FAIL_FIRST,
    GREEN,
    NEW_LINE,
    NEW_TEST,
    SRC,
    TASK,
    ScriptedApprover,
    ScriptedChecks,
    step_coder,
    step_noop_coder,
    step_planner,
    step_reviewer,
    step_tester,
)

REPO = "acme/sandbox"
BRANCH = "agent/R-0001-bookings-crossing-midnight-fail"
FIX_LINE = NEW_LINE.splitlines()[0]  # "var endDate = end < start ? date.AddDays(1) : date;"


@dataclass
class FakeGitHubApi:
    """The REST calls the pipeline makes, recorded. ``fail_create`` makes opening the PR fail."""

    prs: list[dict[str, Any]] = field(default_factory=list)
    bodies: list[tuple[int, str]] = field(default_factory=list)
    comments: list[tuple[int, str]] = field(default_factory=list)
    open_pr: PullRequest | None = None
    fail_create: bool = False
    git_envs: int = 0

    async def git_env(self, repo: str) -> dict[str, str]:
        assert repo == REPO
        self.git_envs += 1
        return git_auth_env("ghs_fake_installation_token_0000000000", "https://github.com")

    async def create_draft_pr(self, repo: str, *, head: str, base: str, title: str, body: str) -> PullRequest:
        if self.fail_create:
            raise GitHubError(
                "GitHub POST /repos/acme/sandbox/pulls returned 403: Resource not accessible", status=403
            )
        self.prs.append({"repo": repo, "head": head, "base": base, "title": title, "body": body})
        self.open_pr = PullRequest(number=42, url=f"https://github.com/{repo}/pull/42")
        return self.open_pr

    async def find_open_pr(self, repo: str, *, head: str) -> PullRequest | None:
        return self.open_pr

    async def update_pr_body(self, repo: str, number: int, body: str) -> None:
        self.bodies.append((number, body))

    async def comment(self, repo: str, number: int, body: str) -> None:
        self.comments.append((number, body))


@dataclass
class Rig:
    store: RunStore
    settings: Settings
    remote: Path
    github: FakeGitHubApi

    def services(self, runtime: FakeRuntime, checks: ScriptedChecks, *, github: bool = True) -> Services:
        api: GitHubApi | None = self.github if github else None
        return Services(
            settings=self.settings, runtime=runtime, checks_factory=lambda w, c, s: checks, github=api
        )

    async def run_to_pr(
        self, runtime: FakeRuntime, checks: ScriptedChecks, *, task: Any = TASK, github: bool = True
    ) -> Run:
        run = await self.store.create_run(task=task, repo=REPO, created_by="t")
        runner = JobRunner(self.store, self.services(runtime, checks, github=github))
        return await runner.drive(run.id, ScriptedApprover(APPROVE), actor="engineer")

    async def run_until_idle(self, run_id: str, runtime: FakeRuntime, checks: ScriptedChecks) -> Run:
        return await JobRunner(self.store, self.services(runtime, checks)).run_until_idle(run_id)

    def remote_head(self, branch: str = BRANCH) -> str:
        return _git(self.remote, "rev-parse", f"refs/heads/{branch}").strip()

    def person_pushes(self, tmp_path: Path, path: str, content: str, *, branch: str = BRANCH) -> str:
        clone = tmp_path / f"person-{len(list(tmp_path.glob('person-*')))}"
        _git(tmp_path, "clone", "-q", "--branch", branch, str(self.remote), str(clone))
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(content)
        _git(clone, "add", "-A")
        _git(clone, "commit", "-q", "-m", "a person's commit")
        _git(clone, "push", "-q", "origin", branch)
        return _git(clone, "rev-parse", "HEAD").strip()


@pytest.fixture
def rig(db: AsyncEngine, source_repo: Path, tmp_path: Path) -> Rig:
    root = tmp_path / "remotes"
    remote = root / "acme" / "sandbox.git"
    remote.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(source_repo), str(remote))
    settings = Settings(
        workspaces_dir=tmp_path / "w",
        runs_dir=tmp_path / "runs",
        transcripts_dir=tmp_path / "t",
        github=GitHubSettings(app_id="1", repos=(REPO,), allowed_users=("alice",), git_url=f"file://{root}"),
    )
    return Rig(RunStore(db), settings, remote, FakeGitHubApi())


def first_run_script() -> list[ScriptedAttempt]:
    return [step_planner(0.1), step_tester(0.2), step_coder(0.3), step_reviewer(cost=0.4)]


def fix_coder(cost: float = 0.1) -> ScriptedAttempt:
    edit = {"path": SRC, "old_text": FIX_LINE, "new_text": FIX_LINE + " // rolls over midnight"}
    return step_coder(
        cost, calls=[ScriptedToolCall(tool="edit_file", args=edit)], summary="explain the rollover"
    )


# ---------------------------------------------------------------- the happy path


async def test_github_run_opens_a_draft_pr_then_fix_then_merge(rig: Rig, tmp_path: Path) -> None:
    fake = FakeRuntime([*first_run_script(), fix_coder(), step_reviewer()])
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN, GREEN])
    run = await rig.run_to_pr(fake, checks)

    # 1. The branch is pushed and a draft PR is open.
    assert run.state == RunState.PR_OPEN, run.reason
    assert run.pr_number == 42
    assert run.branch == BRANCH
    assert run.reason == "draft PR #42 opened"
    assert run.workspace is not None
    head = _git(Path(run.workspace), "rev-parse", "HEAD").strip()
    assert rig.remote_head() == head
    assert rig.remote_head("main") == run.base_sha  # main is never touched
    (pr,) = rig.github.prs
    assert pr["head"] == BRANCH
    assert pr["base"] == "main"
    assert pr["title"] == "[Agent] Bookings crossing midnight fail (R-0001)"
    body = pr["body"]
    assert "Opened by **rezerv-agents** for run **R-0001**" in body
    assert "(approved by engineer)" in body
    assert f"| AC1 | A booking from 23:00 to 01:00 is accepted and lasts 2 hours | `{NEW_TEST}` |" in body
    assert f"| AC2 | Bookings within one day behave as before | `{NEW_TEST}` |" in body
    assert "Base branch before the change: 2 tests: 2 passed, 0 failed, 0 skipped" in body
    assert "Static checks: passed" in body
    assert "**approve**: ok" in body
    assert "$1.00 (planning $0.10, testing $0.20, coding $0.30, reviewing $0.40)" in body
    assert "/agent fix" in body
    events = [e.to_state for e in await rig.store.events(run.id)]
    assert events[-2:] == [RunState.REVIEWING, RunState.PR_OPEN]

    # 2. A person pushes a test file to the branch; then `/agent fix` arrives.
    theirs = rig.person_pushes(tmp_path, "tests/Rezerv.Sample.Tests/Notes.md", "person's notes\n")
    fix = await rig.store.request_fix(
        run.id, actor="github:alice", instruction="comment the midnight rollover", source="https://x/1"
    )
    assert (fix.number, fix.first_round) == (1, 2)
    after = await rig.run_until_idle(run.id, fake, checks)

    assert after.state == RunState.PR_OPEN, after.reason
    assert after.reason == "PR #42 updated for /agent fix #1"
    coder_input = fake.calls[4].task_input
    assert fake.calls[4].role == AgentRole.CODER
    assert "Coding round 2." in coder_input
    assert "<fix_request>\ncomment the midnight rollover\n</fix_request>" in coder_input
    assert "<fix_request>" in fake.calls[5].task_input  # the Reviewer knows what was asked
    # The person's commit (a test file the Coder may not touch) is kept and not blamed on the Coder.
    new_head = rig.remote_head()
    _git(rig.remote, "merge-base", "--is-ancestor", theirs, new_head)
    assert new_head != theirs
    assert len(rig.github.prs) == 1  # no second PR
    ((number, new_body),) = rig.github.bodies
    assert number == 42
    assert "## Changes requested on this PR" in new_body
    assert "1. comment the midnight rollover (by alice)" in new_body
    ((_, comment),) = rig.github.comments
    assert comment.startswith(f"Pushed `{new_head[:10]}` for `/agent fix` #1 (R-0001): explain the rollover")

    # 3. The PR is merged.
    done = await rig.store.close_pr(run.id, merged=True, actor="github:alice")
    assert done is not None
    assert done.state == RunState.DONE


async def test_fix_recreates_a_lost_workspace_from_the_pushed_branch(rig: Rig) -> None:
    fake = FakeRuntime([*first_run_script(), fix_coder(), step_reviewer()])
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN, GREEN])
    run = await rig.run_to_pr(fake, checks)
    assert run.workspace is not None
    shutil.rmtree(run.workspace)
    await rig.store.request_fix(run.id, actor="github:alice", instruction="comment it", source="")
    after = await rig.run_until_idle(run.id, fake, checks)
    assert after.state == RunState.PR_OPEN, after.reason
    assert (Path(run.workspace) / ".git").is_dir()


# ---------------------------------------------------------------- refusals and failures


async def test_push_rejected_when_the_remote_branch_has_other_commits(rig: Rig, tmp_path: Path) -> None:
    # Someone already created our branch name on the remote, with a commit we don't have.
    _git(rig.remote, "branch", BRANCH, "main")
    theirs = rig.person_pushes(tmp_path, "OTHER.md", "x\n")
    run = await rig.run_to_pr(
        FakeRuntime(first_run_script()), ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    )
    assert run.state == RunState.NEEDS_HUMAN
    assert run.reason.startswith("PushRejectedError")
    assert rig.remote_head() == theirs  # refused, never forced
    assert rig.github.prs == []


async def test_github_api_failure_needs_a_human(rig: Rig) -> None:
    rig.github.fail_create = True
    run = await rig.run_to_pr(
        FakeRuntime(first_run_script()), ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    )
    assert run.state == RunState.NEEDS_HUMAN
    assert "GitHubError" in run.reason
    assert "403" in run.reason
    assert run.workspace is not None
    assert rig.remote_head() == _git(Path(run.workspace), "rev-parse", "HEAD").strip()  # the work is safe


async def test_a_retried_publish_reuses_the_open_pr(rig: Rig) -> None:
    rig.github.open_pr = PullRequest(number=7, url="https://github.com/acme/sandbox/pull/7")
    run = await rig.run_to_pr(
        FakeRuntime(first_run_script()), ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    )
    assert run.state == RunState.PR_OPEN
    assert run.pr_number == 7
    assert rig.github.prs == []
    assert [n for n, _ in rig.github.bodies] == [7]
    assert rig.github.comments == []


async def test_github_repo_without_github_set_up_fails(rig: Rig) -> None:
    fake = FakeRuntime([])
    run = await rig.run_to_pr(fake, ScriptedChecks(tests=[]), github=False)
    assert run.state == RunState.FAILED
    assert "GitHub is not set up in this process" in run.reason
    assert fake.calls == []


async def test_manual_only_github_task_leaves_no_workspace(rig: Rig) -> None:
    task = TASK.model_copy(update={"description": "Refunds break in src/Payments/RefundService.cs"})
    run = await rig.run_to_pr(FakeRuntime([]), ScriptedChecks(tests=[]), task=task)
    assert run.state == RunState.MANUAL_ONLY
    assert not (rig.settings.workspaces_dir / run.id).exists()


async def test_base_branch_from_the_repo_config_is_used(rig: Rig, tmp_path: Path, source_repo: Path) -> None:
    config = source_repo / ".agents" / "config.yaml"
    config.write_text(config.read_text().replace("base_branch: main", "base_branch: develop"))
    _git(source_repo, "checkout", "-q", "-b", "develop")
    _git(source_repo, "commit", "-q", "-am", "develop is the base")
    _git(source_repo, "push", "-q", str(rig.remote), "develop")
    _git(rig.remote, "symbolic-ref", "HEAD", "refs/heads/main")  # the remote's default stays main
    develop = rig.remote_head("develop")
    # main's config still says main; but develop's says develop. Point main at develop's config too, so the
    # default branch (main) names develop as the base and the workspace is cloned again from develop.
    rig.person_pushes(tmp_path, ".agents/config.yaml", config.read_text(), branch="main")

    run = await rig.run_to_pr(
        FakeRuntime(first_run_script()), ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN])
    )
    assert run.state == RunState.PR_OPEN, run.reason
    assert run.base_sha == develop
    assert rig.github.prs[0]["base"] == "develop"


async def test_each_fix_gets_its_own_round_limit(rig: Rig) -> None:
    # sample config: max_review_rounds 3 -> 4 Coder rounds per cycle
    changes = [step_reviewer("request_changes") for _ in range(4)]
    fix_cycle = [x for n in range(4) for x in (step_noop_coder(n), changes[n])]
    fake = FakeRuntime([*first_run_script(), *fix_cycle])
    checks = ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN, GREEN, GREEN, GREEN, GREEN])
    run = await rig.run_to_pr(fake, checks)
    await rig.store.request_fix(run.id, actor="github:alice", instruction="tidy", source="")
    after = await rig.run_until_idle(run.id, fake, checks)
    assert after.state == RunState.NEEDS_HUMAN
    assert after.reason.startswith("review rounds exhausted")
    coder_rounds = [c for c in fake.calls[4:] if c.role == AgentRole.CODER]
    assert len(coder_rounds) == 4
    assert "Coding round 5." in coder_rounds[-1].task_input


def test_cycle_payloads() -> None:
    assert Cycle.of({}).payload() == {"round": 1}
    first = Cycle.of({"round": 3, "first_round": 3, "fix": 1})
    assert first.next_round().payload() == {"round": 4, "first_round": 3, "fix": 1}
    assert first.with_since("abc").next_round().payload() == {
        "round": 4,
        "first_round": 3,
        "fix": 1,
        "since": "abc",
    }


class MergedMidStage(ScriptedChecks):
    """Checks that, while the Coder's checks run, let the PR be merged (a webhook in another process)."""

    def __init__(self, store: RunStore, run_id: str, tests: list[Any]) -> None:
        super().__init__(tests=tests)
        self.store = store
        self.run_id = run_id
        self.armed = False

    async def tests(self) -> Any:
        if self.armed:
            self.armed = False
            await self.store.close_pr(self.run_id, merged=True, actor="github:alice")
        return await super().tests()


async def test_pr_merged_while_a_fix_runs_does_not_crash_the_runner(rig: Rig) -> None:
    fake = FakeRuntime([*first_run_script(), fix_coder(), step_reviewer()])
    run = await rig.run_to_pr(fake, ScriptedChecks(tests=[BASELINE, FAIL_FIRST, GREEN]))
    checks = MergedMidStage(rig.store, run.id, [GREEN])
    await rig.store.request_fix(run.id, actor="github:alice", instruction="comment it", source="")
    checks.armed = True
    after = await rig.run_until_idle(run.id, fake, checks)

    assert after.state == RunState.NEEDS_HUMAN
    assert after.reason == "PR #42 was merged while the run was CODING"
    coding = await rig.store.stage_results(run.id, "coding")
    assert coding[-1].attempt == 2  # the round's results are still recorded
    assert await rig.store.active_job(run.id) is None  # the job is finished, nothing queued after it
    assert rig.github.bodies == []  # nothing published for a merged PR
