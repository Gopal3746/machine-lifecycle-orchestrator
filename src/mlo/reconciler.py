"""Compare desired state with recorded state, then close the gap.

plan() is pure: it reads statuses and returns what would happen. apply()
carries a plan out one transition at a time, saving each before moving on.

A working phase means "entered, work not yet confirmed done". So a machine
left in one by a crash is resumed by running that phase's work again.
"""

from collections.abc import Callable
from dataclasses import dataclass

from mlo.driver import Driver, DriverError
from mlo.inventory import DesiredState, Machine
from mlo.lifecycle import WORKING, Phase, Status
from mlo.store import Store

BUILD = (
    Phase.PENDING,
    Phase.PROVISIONING,
    Phase.BURN_IN,
    Phase.CONFIGURING,
    Phase.VALIDATING,
    Phase.READY,
)
REMOVE = (Phase.DECOMMISSIONING, Phase.DECOMMISSIONED)

# The driver method that does each working phase's work.
WORK = {
    Phase.PROVISIONING: "provision",
    Phase.BURN_IN: "burn_in",
    Phase.CONFIGURING: "configure",
    Phase.VALIDATING: "validate",
    Phase.DECOMMISSIONING: "decommission",
}

Report = Callable[[str, Status | None, Status], None]


@dataclass(frozen=True)
class MachinePlan:
    name: str
    machine: Machine | None  # None if no longer in the inventory
    current: Status | None  # None if never seen
    resume: bool = False  # rerun the current phase's work first
    steps: tuple[Phase, ...] = ()  # phases to enter, in order
    note: str | None = None  # why nothing will happen

    @property
    def changes(self) -> bool:
        return self.resume or bool(self.steps)


def plan(
    machines: dict[str, Machine], statuses: dict[str, Status]
) -> list[MachinePlan]:
    plans = []
    for name in sorted(machines.keys() | statuses.keys()):
        machine, status = machines.get(name), statuses.get(name)
        if machine is None:
            if status.phase is not Phase.DECOMMISSIONED:
                note = "not in inventory; left alone (set desired_state: absent)"
                plans.append(MachinePlan(name, None, status, note=note))
            continue
        plans.append(_plan_one(machine, status))
    return plans


def _plan_one(machine: Machine, status: Status | None) -> MachinePlan:
    def make(resume=False, steps=(), note=None):
        return MachinePlan(machine.name, machine, status, resume, tuple(steps), note)

    phase = status.phase if status else None
    if machine.desired_state is DesiredState.ABSENT:
        if phase in (None, Phase.DECOMMISSIONED):
            return make()
        if phase is Phase.DECOMMISSIONING:
            return make(resume=True, steps=REMOVE[1:])
        return make(steps=REMOVE)  # from any phase, failed included

    if phase is Phase.FAILED:
        # Automatic retry arrives in a later commit. Never guess at it here.
        return make(note=f"failed during {status.failed_during}: {status.reason}")
    if phase in (None, Phase.DECOMMISSIONED):
        return make(steps=BUILD)
    if phase is Phase.DECOMMISSIONING:
        # Finish tearing down a half-removed machine before building it again.
        return make(resume=True, steps=(*REMOVE[1:], *BUILD))
    rest = BUILD[BUILD.index(phase) + 1 :]
    return make(resume=phase in WORKING, steps=rest)


def apply(
    plans: list[MachinePlan],
    store: Store,
    driver: Driver,
    report: Report = lambda name, old, new: None,
) -> dict[str, Status | None]:
    """Carry out each plan. A failure stops that machine, not the others."""
    return {p.name: _apply_one(p, store, driver, report) for p in plans}


def _apply_one(p: MachinePlan, store: Store, driver: Driver, report: Report):
    status = p.current
    if p.resume:
        status = _work(p, status, store, driver, report)
    for target in p.steps:
        if status is not None and status.phase is Phase.FAILED:
            break
        if status is None:
            new = store.create(p.name)
        else:
            new = status.advance(target)
            store.save(p.name, status, new)
        report(p.name, status, new)
        status = new
        if target in WORKING:
            status = _work(p, status, store, driver, report)
    return status


def _work(p: MachinePlan, status: Status, store: Store, driver, report) -> Status:
    try:
        getattr(driver, WORK[status.phase])(p.machine)
    except DriverError as exc:
        failed = status.fail(str(exc) or type(exc).__name__)
        store.save(p.name, status, failed)
        report(p.name, status, failed)
        return failed
    # Anything else is a bug or a crash: let it propagate. The machine stays in
    # its working phase, and the next apply resumes it.
    return status
