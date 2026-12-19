"""The phases a machine moves through, and the only moves allowed.

This module is pure: no disk, network or clock. It decides what is legal;
the reconciler decides what to do.
"""

from dataclasses import dataclass
from enum import StrEnum


class Phase(StrEnum):
    PENDING = "pending"
    PROVISIONING = "provisioning"
    BURN_IN = "burn_in"
    CONFIGURING = "configuring"
    VALIDATING = "validating"
    READY = "ready"
    FAILED = "failed"
    DECOMMISSIONING = "decommissioning"
    DECOMMISSIONED = "decommissioned"


# Moves made with advance(). FAILED is absent as a target because only fail()
# may enter it, and has no targets of its own except removal because only
# retry() may resume the interrupted phase.
TRANSITIONS: dict[Phase, frozenset[Phase]] = {
    Phase.PENDING: frozenset({Phase.PROVISIONING, Phase.DECOMMISSIONING}),
    Phase.PROVISIONING: frozenset({Phase.BURN_IN, Phase.DECOMMISSIONING}),
    Phase.BURN_IN: frozenset({Phase.CONFIGURING, Phase.DECOMMISSIONING}),
    Phase.CONFIGURING: frozenset({Phase.VALIDATING, Phase.DECOMMISSIONING}),
    Phase.VALIDATING: frozenset({Phase.READY, Phase.DECOMMISSIONING}),
    # Configuration drift re-enters at CONFIGURING, a health re-check at
    # VALIDATING. Neither repeats burn-in on a machine that is in use.
    Phase.READY: frozenset(
        {Phase.CONFIGURING, Phase.VALIDATING, Phase.DECOMMISSIONING}
    ),
    Phase.FAILED: frozenset({Phase.DECOMMISSIONING}),
    Phase.DECOMMISSIONING: frozenset({Phase.DECOMMISSIONED}),
    Phase.DECOMMISSIONED: frozenset({Phase.PENDING}),
}

# Phases that do work, and so can fail.
WORKING = frozenset(
    {
        Phase.PROVISIONING,
        Phase.BURN_IN,
        Phase.CONFIGURING,
        Phase.VALIDATING,
        Phase.DECOMMISSIONING,
    }
)


class IllegalTransition(Exception):
    """A move the lifecycle does not allow."""


@dataclass(frozen=True)
class Status:
    """Where one machine is. Moves return a new Status; none change this one."""

    phase: Phase = Phase.PENDING
    failed_during: Phase | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        # Also guards statuses rebuilt from storage, not just ones made here.
        if self.phase is Phase.FAILED:
            if self.failed_during not in WORKING or not self.reason:
                raise ValueError("a failed status needs a working phase and a reason")
        elif self.failed_during is not None or self.reason is not None:
            raise ValueError(f"a {self.phase} status cannot carry failure details")

    def advance(self, target: Phase) -> "Status":
        if target not in TRANSITIONS[self.phase]:
            raise IllegalTransition(f"{self.phase} -> {target}")
        return Status(target)

    def fail(self, reason: str) -> "Status":
        if self.phase not in WORKING:
            raise IllegalTransition(f"{self.phase} -> {Phase.FAILED}")
        return Status(Phase.FAILED, failed_during=self.phase, reason=reason)

    def retry(self) -> "Status":
        """Resume the phase that failed, never a later one."""
        if self.failed_during is None:
            raise IllegalTransition(f"cannot retry from {self.phase}")
        return Status(self.failed_during)
