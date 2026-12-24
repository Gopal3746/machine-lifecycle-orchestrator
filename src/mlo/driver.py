"""What the reconciler asks of a machine backend.

Every method must be idempotent: after a crash the reconciler runs the
interrupted step again, so a second call must succeed without redoing harm.
"""

from collections.abc import Iterable
from typing import Protocol

from mlo.inventory import Machine

ACTIONS = ("provision", "burn_in", "configure", "validate", "decommission")


class DriverError(Exception):
    """The step failed in an expected way. The machine is marked failed."""


class Driver(Protocol):
    def provision(self, machine: Machine) -> None: ...
    def burn_in(self, machine: Machine) -> None: ...
    def configure(self, machine: Machine) -> None: ...
    def validate(self, machine: Machine) -> None: ...
    def decommission(self, machine: Machine) -> None: ...


class FakeDriver:
    """Succeeds instantly and touches nothing. For tests and demos.

    fail: (machine name, action) pairs that raise DriverError.
    """

    def __init__(self, fail: Iterable[tuple[str, str]] = ()):
        self.fail = set(fail)
        unknown = {action for _, action in self.fail} - set(ACTIONS)
        if unknown:
            raise ValueError(f"unknown action(s): {', '.join(sorted(unknown))}")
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

    def validate(self, machine: Machine) -> None:
        self._do("validate", machine)

    def decommission(self, machine: Machine) -> None:
        self._do("decommission", machine)
