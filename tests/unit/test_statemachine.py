"""The run state machine (BUILD_SPEC.md section 5): the allowed edges and, above all, the refused ones."""

from __future__ import annotations

from itertools import pairwise

import pytest

from rezerv_agents.statemachine import (
    NON_TERMINAL,
    TERMINAL,
    TRANSITIONS,
    InvalidTransitionError,
    RunState,
    asana_status,
    can_transition,
    check_transition,
)

S = RunState

HAPPY_PATH = [
    S.RECEIVED,
    S.INTAKE,
    S.CONTEXT,
    S.PLANNING,
    S.AWAITING_APPROVAL,
    S.APPROVED,
    S.TESTING,
    S.CODING,
    S.REVIEWING,
    S.DONE,
]


def test_happy_path_is_allowed() -> None:
    for a, b in pairwise(HAPPY_PATH):
        check_transition("R-0001", a, b)


@pytest.mark.parametrize("state", sorted(NON_TERMINAL))
def test_any_open_state_can_escape_to_a_human_or_fail(state: RunState) -> None:
    assert can_transition(state, S.NEEDS_HUMAN)
    assert can_transition(state, S.FAILED)


@pytest.mark.parametrize("state", sorted(TERMINAL))
def test_terminal_states_never_move(state: RunState) -> None:
    assert not any(a == state for a, _ in TRANSITIONS)
    for target in RunState:
        with pytest.raises(InvalidTransitionError):
            check_transition("R-0001", state, target)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (S.PLANNING, S.APPROVED),  # approval cannot be skipped
        (S.PLANNING, S.TESTING),
        (S.AWAITING_APPROVAL, S.TESTING),
        (S.RECEIVED, S.PLANNING),  # intake cannot be skipped
        (S.TESTING, S.REVIEWING),  # code must be written and checked
        (S.CODING, S.DONE),  # review cannot be skipped
        (S.PLANNING, S.MANUAL_ONLY),  # manual-only only from intake (section 5)
        (S.RECEIVED, S.CANCELLED),
        (S.CODING, S.CODING),  # rounds are stage attempts, not transitions
    ],
)
def test_shortcuts_are_refused(a: RunState, b: RunState) -> None:
    with pytest.raises(InvalidTransitionError, match=f"R-0007: transition {a} -> {b} is not allowed"):
        check_transition("R-0007", a, b)


def test_revise_and_changes_requested_loop_back() -> None:
    assert can_transition(S.AWAITING_APPROVAL, S.PLANNING)
    assert can_transition(S.REVIEWING, S.CODING)
    assert can_transition(S.PR_OPEN, S.CODING)


def test_every_state_has_an_asana_status() -> None:
    assert {asana_status(s) for s in RunState} <= {
        "Planning",
        "Plan ready",
        "Testing & coding",
        "In review",
        "PR open",
        "Done",
        "Needs human",
        "Cancelled",
    }
    assert asana_status(S.FAILED) == "Needs human"
