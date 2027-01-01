"""What the reconciler asks of a machine backend.

Every method must be idempotent: after a crash the reconciler runs the
interrupted step again, so a second call must succeed without redoing harm.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from mlo.inventory import Machine
from mlo.lifecycle import Phase

ACTIONS = ("provision", "burn_in", "configure", "validate", "decommission")


class DriverError(Exception):
    """The step failed in an expected way. The machine is marked failed."""


@dataclass(frozen=True)
class Finding:
    """One way a ready machine no longer matches what it should be."""

    kind: str  # power, hardware, config, unreachable...
    detail: str
    # Where to send the machine: CONFIGURING re-applies the configuration,
    # VALIDATING re-checks it (and fails visibly if software cannot fix it).
    repair: Phase


class Driver(Protocol):
    def provision(self, machine: Machine) -> None: ...
    def burn_in(self, machine: Machine) -> None: ...
    def configure(self, machine: Machine) -> None: ...
    def validate(self, machine: Machine) -> None: ...
    def decommission(self, machine: Machine) -> None: ...

    def inspect(self, machine: Machine) -> list[Finding]:
        """Look at a ready machine without changing it. Empty means no drift."""
        ...


# Drift the fake driver can pretend to find, and how each is repaired.
FAKE_DRIFT = {
    "power": Phase.CONFIGURING,
    "config": Phase.CONFIGURING,
    "hardware": Phase.VALIDATING,
}


class FakeDriver:
    """Succeeds instantly and touches nothing. For tests and demos.

    fail: (machine name, action) pairs that raise DriverError.
    drift: (machine name, kind) pairs that inspect() reports until the
    machine is next configured.
    """

    def __init__(
        self,
        fail: Iterable[tuple[str, str]] = (),
        drift: Iterable[tuple[str, str]] = (),
    ):
        self.fail, self.drift = set(fail), set(drift)
        unknown = {action for _, action in self.fail} - set(ACTIONS)
        if unknown:
            raise ValueError(f"unknown action(s): {', '.join(sorted(unknown))}")
        unknown = {kind for _, kind in self.drift} - FAKE_DRIFT.keys()
        if unknown:
            raise ValueError(f"unknown drift kind(s): {', '.join(sorted(unknown))}")
        self.calls: list[tuple[str, str]] = []

    def _do(self, action: str, machine: Machine) -> None:
        self.calls.append((machine.name, action))
        if (machine.name, action) in self.fail:
            raise DriverError(f"injected {action} failure")

    def provision(self, machine: Machine) -> None:
        self._do("provision", machine)

    def burn_in(self, machine: Machine) -> None:
        self._do("burn_in", machine)

    def configure(self, machine: Machine) -> None:
        self._do("configure", machine)
        # Configuring repairs power and config drift; hardware stays wrong.
        self.drift = {
            (name, kind)
            for name, kind in self.drift
            if name != machine.name or FAKE_DRIFT[kind] is not Phase.CONFIGURING
        }

    def validate(self, machine: Machine) -> None:
        self._do("validate", machine)

    def decommission(self, machine: Machine) -> None:
        self._do("decommission", machine)

    def inspect(self, machine: Machine) -> list[Finding]:
        self.calls.append((machine.name, "inspect"))
        return [
            Finding(kind, f"injected {kind} drift", FAKE_DRIFT[kind])
            for name, kind in sorted(self.drift)
            if name == machine.name
        ]
