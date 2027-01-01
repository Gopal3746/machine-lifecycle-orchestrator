"""Compare desired state with recorded state, then close the gap.

plan() is pure: it reads statuses and returns what would happen. apply()
carries a plan out one transition at a time, saving each before moving on.

A working phase means "entered, work not yet confirmed done". So a machine
left in one by a crash is resumed by running that phase's work again.

A ready machine is not trusted to stay ready: inspect() asks the driver
whether it still matches, and plan() sends any that drifted back through
configuring or validating. Burn-in is never repeated on a machine in use.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from mlo.driver import Driver, DriverError, Finding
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

Report = Callable[[str, Status | None, Status, str | None], None]


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff: wait base, then 2x base, 4x base... up to cap."""

    max_attempts: int = 3  # tries per phase, the first one included
    base: timedelta = timedelta(seconds=30)
    cap: timedelta = timedelta(minutes=10)

    def __post_init__(self) -> None:
        if self.max_attempts < 1 or self.base < timedelta(0):
            raise ValueError("need max_attempts >= 1 and a non-negative base")

    def delay(self, failures: int) -> timedelta:
        """How long to wait after the given number of failures."""
        return min(self.cap, self.base * 2 ** (failures - 1))


@dataclass(frozen=True)
class MachinePlan:
    name: str
    machine: Machine | None  # None if no longer in the inventory
    current: Status | None  # None if never seen
    resume: bool = False  # rerun the current phase's work first
    retry: int | None = None  # leave FAILED and make this attempt, then go on
    steps: tuple[Phase, ...] = ()  # phases to enter, in order
    note: str | None = None  # why nothing will happen
    drift: tuple[str, ...] = ()  # why a ready machine is being repaired

    @property
    def changes(self) -> bool:
        return self.resume or self.retry is not None or bool(self.steps)


def inspect(
    machines: dict[str, Machine], statuses: dict[str, Status], driver: Driver
) -> dict[str, list[Finding]]:
    """Ask the driver about every machine that is ready and meant to stay so."""
    findings = {}
    for name, status in sorted(statuses.items()):
        machine = machines.get(name)
        if (
            machine is None
            or machine.desired_state is not DesiredState.READY
            or status.phase is not Phase.READY
        ):
            continue
        try:
            found = driver.inspect(machine)
        except DriverError as exc:
            found = [Finding("unreachable", str(exc), Phase.VALIDATING)]
        if found:
            findings[name] = found
    return findings


def plan(
    machines: dict[str, Machine],
    statuses: dict[str, Status],
    *,
    failed_since: dict[str, datetime] | None = None,
    now: datetime | None = None,
    policy: RetryPolicy = RetryPolicy(),
    findings: dict[str, list[Finding]] | None = None,
) -> list[MachinePlan]:
    """failed_since gives when each failure happened; missing means retry now.

    findings comes from inspect(); a ready machine without any is up to date.
    """
    failed_since = failed_since or {}
    findings = findings or {}
    now = now or datetime.now(UTC)
    plans = []
    for name in sorted(machines.keys() | statuses.keys()):
        machine, status = machines.get(name), statuses.get(name)
        if machine is None:
            if status.phase is not Phase.DECOMMISSIONED:
                note = "not in inventory; left alone (set desired_state: absent)"
                plans.append(MachinePlan(name, None, status, note=note))
            continue
        p = _plan_one(machine, status, failed_since.get(name), now, policy)
        if p.current == Status(Phase.READY) and findings.get(name):
            p = _repair(p, findings[name])
        plans.append(p)
    return plans


def _repair(p: MachinePlan, found: list[Finding]) -> MachinePlan:
    # Re-applying the configuration covers everything re-checking does.
    configure = any(f.repair is Phase.CONFIGURING for f in found)
    start = Phase.CONFIGURING if configure else Phase.VALIDATING
    steps = BUILD[BUILD.index(start) :]
    drift = tuple(f"{f.kind}: {f.detail}" for f in found)
    return MachinePlan(p.name, p.machine, p.current, steps=steps, drift=drift)


def _plan_one(machine, status, failed_at, now, policy) -> MachinePlan:
    def make(resume=False, retry=None, steps=(), note=None):
        return MachinePlan(
            machine.name, machine, status, resume, retry, tuple(steps), note
        )

    phase = status.phase if status else None
    if machine.desired_state is DesiredState.ABSENT:
        if phase in (None, Phase.DECOMMISSIONED):
            return make()
        if phase is Phase.DECOMMISSIONING:
            return make(resume=True, steps=REMOVE[1:])
        return make(steps=REMOVE)  # from any phase, failed included

    if phase in (None, Phase.DECOMMISSIONED):
        return make(steps=BUILD)
    if phase is Phase.FAILED:
        failure = f"failed during {status.failed_during}: {status.reason}"
        if status.attempts >= policy.max_attempts:
            return make(
                note=f"{failure}; gave up after {status.attempts} attempt(s)"
                f" (fix it, then run: mlo retry {machine.name})"
            )
        due = failed_at + policy.delay(status.attempts) if failed_at else now
        if now < due:
            return make(
                note=f"{failure}; attempt {status.attempts + 1} of"
                f" {policy.max_attempts} at {due:%H:%M:%S} UTC"
            )
        return make(retry=status.attempts + 1, steps=_after(status.retry().phase))
    return make(resume=phase in WORKING, steps=_after(phase))


def _after(phase: Phase) -> tuple[Phase, ...]:
    """Phases to enter once this phase's work is done, to reach READY."""
    if phase is Phase.DECOMMISSIONING:
        # Finish tearing down a half-removed machine before building it again.
        return (*REMOVE[1:], *BUILD)
    return BUILD[BUILD.index(phase) + 1 :]


def apply(
    plans: list[MachinePlan],
    store: Store,
    driver: Driver,
    report: Report = lambda name, old, new, note: None,
) -> dict[str, Status | None]:
    """Carry out each plan. A failure stops that machine, not the others."""
    return {p.name: _apply_one(p, store, driver, report) for p in plans}


def _apply_one(p: MachinePlan, store: Store, driver: Driver, report: Report):
    status = p.current
    if p.retry is not None:
        retried = status.retry()
        note = f"attempt {p.retry}"
        store.save(p.name, status, retried, note=note)
        report(p.name, status, retried, note)
        status = retried
    if p.resume or p.retry is not None:
        status = _work(p, status, store, driver, report)
    for target in p.steps:
        if status is not None and status.phase is Phase.FAILED:
            break
        note = None
        if status is None:
            new = store.create(p.name)
        else:
            new = status.advance(target)
            if status.phase is Phase.READY and p.drift:
                note = "drift: " + "; ".join(p.drift)  # why it left ready
            store.save(p.name, status, new, note=note)
        report(p.name, status, new, note)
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
        report(p.name, status, failed, failed.reason)
        return failed
    # Anything else is a bug or a crash: let it propagate. The machine stays in
    # its working phase, and the next apply resumes it.
    return status
