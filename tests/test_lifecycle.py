from itertools import product

import pytest

from mlo.lifecycle import TRANSITIONS, WORKING, IllegalTransition, Phase, Status

HAPPY_PATH = [
    Phase.PROVISIONING,
    Phase.BURN_IN,
    Phase.CONFIGURING,
    Phase.VALIDATING,
    Phase.READY,
]


def status_in(phase):
    if phase is Phase.FAILED:
        return Status(Phase.PROVISIONING).fail("boom")
    return Status(phase)


def reachable(start, without=None):
    """Phases reachable from start using advance() only."""
    seen, todo = set(), [start]
    while todo:
        for target in TRANSITIONS[todo.pop()]:
            if target not in seen and target is not without:
                seen.add(target)
                todo.append(target)
    return seen


def test_happy_path():
    status = Status()
    for phase in HAPPY_PATH:
        status = status.advance(phase)
    assert status == Status(Phase.READY)


@pytest.mark.parametrize("source,target", list(product(Phase, Phase)))
def test_advance_allows_exactly_the_table(source, target):
    status = status_in(source)
    if target in TRANSITIONS[source]:
        assert status.advance(target).phase is target
    else:
        with pytest.raises(IllegalTransition):
            status.advance(target)


def test_table_covers_every_phase():
    assert set(TRANSITIONS) == set(Phase)


def test_advance_can_never_enter_failed():
    assert all(Phase.FAILED not in targets for targets in TRANSITIONS.values())


@pytest.mark.parametrize("gate", [Phase.BURN_IN, Phase.CONFIGURING, Phase.VALIDATING])
def test_new_machine_cannot_reach_ready_without(gate):
    assert Phase.READY in reachable(Phase.PENDING)
    assert Phase.READY not in reachable(Phase.PENDING, without=gate)


def test_drift_repair_does_not_repeat_burn_in():
    status = Status(Phase.READY)
    for phase in [Phase.CONFIGURING, Phase.VALIDATING, Phase.READY]:
        status = status.advance(phase)
    assert status.phase is Phase.READY


@pytest.mark.parametrize("phase", Phase)
def test_every_phase_can_be_removed(phase):
    assert Phase.DECOMMISSIONED in reachable(phase) | {phase}


@pytest.mark.parametrize("phase", sorted(WORKING))
def test_retry_resumes_the_phase_that_failed(phase):
    failed = Status(phase).fail("timed out")
    assert (failed.phase, failed.failed_during) == (Phase.FAILED, phase)
    assert (failed.reason, failed.attempts) == ("timed out", 1)
    resumes = Phase.CONFIGURING if phase is Phase.VALIDATING else phase
    assert failed.retry() == Status(resumes, attempts=1)
    assert failed.retry(reset=True) == Status(resumes)


def test_configure_and_validate_share_one_retry_budget():
    status = Status(Phase.VALIDATING).fail("power is Off")
    for _ in range(2):
        status = status.retry().advance(Phase.VALIDATING).fail("power is Off")
    assert status.attempts == 3  # not reset by passing through configuring
    assert status.retry().advance(Phase.VALIDATING).advance(Phase.READY) == Status(
        Phase.READY
    )


def test_failures_are_counted_until_the_phase_succeeds():
    status = Status(Phase.BURN_IN).fail("a").retry().fail("b")
    assert status.attempts == 2
    assert status.retry().advance(Phase.CONFIGURING) == Status(Phase.CONFIGURING)


@pytest.mark.parametrize("phase", sorted(set(Phase) - WORKING))
def test_idle_phases_cannot_fail(phase):
    with pytest.raises(IllegalTransition):
        status_in(phase).fail("boom")


def test_only_failed_can_retry():
    with pytest.raises(IllegalTransition):
        Status(Phase.READY).retry()


@pytest.mark.parametrize(
    "fields",
    [
        {"phase": Phase.FAILED},
        {"phase": Phase.FAILED, "failed_during": Phase.READY, "reason": "x"},
        {"phase": Phase.FAILED, "failed_during": Phase.BURN_IN, "reason": ""},
        {"phase": Phase.READY, "reason": "x"},
        {"phase": Phase.FAILED, "failed_during": Phase.BURN_IN, "reason": "x"},
        {"phase": Phase.READY, "attempts": 1},
        {"phase": Phase.BURN_IN, "attempts": -1},
    ],
)
def test_contradictory_status_is_rejected(fields):
    with pytest.raises(ValueError):
        Status(**fields)
