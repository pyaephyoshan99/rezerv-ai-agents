"""Run state machine (BUILD_SPEC.md section 5). All allowed transitions are in ONE table: ``TRANSITIONS``.

Any other transition raises ``InvalidTransitionError``. Every transition is recorded as an audit event by the
store (``run_id, from, to, actor, reason, timestamp``).

Notes on this implementation
- ``APPROVED`` sits between ``AWAITING_APPROVAL`` and ``TESTING`` (it appears in the section 5 Asana mapping):
  approval is recorded immediately, and the Tester job then moves the run on.
- ``REVIEWING -> DONE`` is for **local runs only** (no GitHub integration configured); approved for M4 because
  PRs arrive in M5. The pipeline chooses it only when there is no GitHub integration (always, until M5).
- Retries inside a stage (Tester retry, Coder rounds after failing checks) keep the run in the same state, so
  they are stage attempts, not transitions.
- A plan that touches manual-only paths moves ``PLANNING -> NEEDS_HUMAN`` (the generic error/stop edge),
  because section 5 only allows ``MANUAL_ONLY`` from ``INTAKE``.
"""

from __future__ import annotations

from enum import StrEnum


class RunState(StrEnum):
    RECEIVED = "RECEIVED"
    INTAKE = "INTAKE"
    CONTEXT = "CONTEXT"
    PLANNING = "PLANNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    APPROVED = "APPROVED"
    TESTING = "TESTING"
    CODING = "CODING"
    REVIEWING = "REVIEWING"
    PR_OPEN = "PR_OPEN"
    DONE = "DONE"
    NEEDS_HUMAN = "NEEDS_HUMAN"
    MANUAL_ONLY = "MANUAL_ONLY"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


S = RunState

TERMINAL: frozenset[RunState] = frozenset({S.DONE, S.NEEDS_HUMAN, S.MANUAL_ONLY, S.FAILED, S.CANCELLED})

# States in which a job (or a human) may still move the run forward.
NON_TERMINAL: frozenset[RunState] = frozenset(set(RunState) - TERMINAL)

# States in which the run waits for a human and no job should be running.
WAITING: frozenset[RunState] = frozenset({S.AWAITING_APPROVAL, S.PR_OPEN})

_FLOW: frozenset[tuple[RunState, RunState]] = frozenset(
    {
        (S.RECEIVED, S.INTAKE),
        (S.INTAKE, S.MANUAL_ONLY),
        (S.INTAKE, S.CONTEXT),
        (S.CONTEXT, S.PLANNING),
        (S.PLANNING, S.AWAITING_APPROVAL),
        (S.AWAITING_APPROVAL, S.APPROVED),  # approve
        (S.AWAITING_APPROVAL, S.PLANNING),  # revise
        (S.AWAITING_APPROVAL, S.CANCELLED),  # stop
        (S.APPROVED, S.TESTING),
        (S.TESTING, S.CODING),
        (S.CODING, S.REVIEWING),
        (S.REVIEWING, S.PR_OPEN),  # approved (M5)
        (S.REVIEWING, S.DONE),  # approved, local runs only (M4 decision)
        (S.REVIEWING, S.CODING),  # changes requested, within max rounds
        (S.PR_OPEN, S.CODING),  # /agent fix (M5)
        (S.PR_OPEN, S.DONE),  # merged
        (S.PR_OPEN, S.CANCELLED),  # closed
    }
)

# "Any non-terminal state - error / budget exceeded / kill switch -> NEEDS_HUMAN or FAILED"
_ESCAPES: frozenset[tuple[RunState, RunState]] = frozenset(
    {(state, target) for state in NON_TERMINAL for target in (S.NEEDS_HUMAN, S.FAILED)}
)

TRANSITIONS: frozenset[tuple[RunState, RunState]] = _FLOW | _ESCAPES


class InvalidTransitionError(Exception):
    def __init__(self, run_id: str, from_state: RunState, to_state: RunState) -> None:
        super().__init__(f"{run_id}: transition {from_state} -> {to_state} is not allowed")
        self.from_state = from_state
        self.to_state = to_state


def can_transition(from_state: RunState, to_state: RunState) -> bool:
    return (from_state, to_state) in TRANSITIONS


def check_transition(run_id: str, from_state: RunState, to_state: RunState) -> None:
    if not can_transition(from_state, to_state):
        raise InvalidTransitionError(run_id, from_state, to_state)


# Section 5: mapping to the Asana "Agent status" field (used from M6).
_ASANA_STATUS: dict[RunState, str] = {
    S.RECEIVED: "Planning",
    S.INTAKE: "Planning",
    S.CONTEXT: "Planning",
    S.PLANNING: "Planning",
    S.AWAITING_APPROVAL: "Plan ready",
    S.APPROVED: "Testing & coding",
    S.TESTING: "Testing & coding",
    S.CODING: "Testing & coding",
    S.REVIEWING: "In review",
    S.PR_OPEN: "PR open",
    S.DONE: "Done",
    S.NEEDS_HUMAN: "Needs human",
    S.MANUAL_ONLY: "Needs human",
    S.FAILED: "Needs human",
    S.CANCELLED: "Cancelled",
}


def asana_status(state: RunState) -> str:
    return _ASANA_STATUS[state]
