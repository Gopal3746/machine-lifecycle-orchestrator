from contextlib import closing
from pathlib import Path

import pytest

from mlo.cli import main
from mlo.driver import DriverError, FakeDriver
from mlo.inventory import Machine
from mlo.lifecycle import Phase, Status
from mlo.reconciler import BUILD, REMOVE, apply, plan
from mlo.store import StaleState, Store

REPO = Path(__file__).parent.parent
BUILD_ACTIONS = ["provision", "burn_in", "configure", "validate"]


def machine(name="web-01", desired="ready", port=2201):
    return Machine.model_validate(
        {
            "name": name,
            "role": "web",
            "desired_state": desired,
            "hardware": {"cpus": 2, "memory_mb": 1024, "disk_gb": 10},
            "network": {"mac": f"52:54:00:00:00:{port - 2200:02x}", "ssh_port": port},
        }
    )


def inventory(*machines):
    return {m.name: m for m in machines}


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "state.db")) as s:
        yield s


def run(store, machines, driver=None):
    driver = driver or FakeDriver()
    return apply(plan(machines, store.all()), store, driver), driver


# --- plan -----------------------------------------------------------------


def test_new_machine_gets_the_full_build():
    (p,) = plan(inventory(machine()), {})
    assert (p.current, p.resume, p.steps) == (None, False, BUILD)


def test_ready_machine_is_up_to_date():
    (p,) = plan(inventory(machine()), {"web-01": Status(Phase.READY)})
    assert not p.changes and p.note is None


def test_interrupted_phase_is_resumed():
    (p,) = plan(inventory(machine()), {"web-01": Status(Phase.CONFIGURING)})
    assert p.resume and p.steps == (Phase.VALIDATING, Phase.READY)


def test_failed_machine_is_not_retried():
    failed = Status(Phase.BURN_IN).fail("memory errors")
    (p,) = plan(inventory(machine()), {"web-01": failed})
    assert not p.changes
    assert p.note == "failed during burn_in: memory errors"


@pytest.mark.parametrize(
    "status", [Status(Phase.READY), Status(Phase.BURN_IN).fail("x")]
)
def test_absent_machine_is_removed(status):
    (p,) = plan(inventory(machine(desired="absent")), {"web-01": status})
    assert (p.resume, p.steps) == (False, REMOVE)


@pytest.mark.parametrize("statuses", [{}, {"web-01": Status(Phase.DECOMMISSIONED)}])
def test_absent_machine_that_is_gone_needs_nothing(statuses):
    (p,) = plan(inventory(machine(desired="absent")), statuses)
    assert not p.changes


def test_half_removed_machine_is_finished_then_rebuilt():
    (p,) = plan(inventory(machine()), {"web-01": Status(Phase.DECOMMISSIONING)})
    assert p.resume and p.steps == (Phase.DECOMMISSIONED, *BUILD)


def test_machine_missing_from_inventory_is_left_alone():
    statuses = {"old-01": Status(Phase.READY), "gone-01": Status(Phase.DECOMMISSIONED)}
    (p,) = plan({}, statuses)
    assert p.name == "old-01" and not p.changes and "not in inventory" in p.note


# --- apply ----------------------------------------------------------------


def test_apply_builds_every_machine(store):
    machines = inventory(machine("web-01"), machine("web-02", port=2202))
    results, driver = run(store, machines)
    assert results == {name: Status(Phase.READY) for name in machines}
    assert [a for n, a in driver.calls if n == "web-01"] == BUILD_ACTIONS
    assert len(store.events("web-01")) == len(BUILD)


def test_second_apply_changes_nothing(store):
    machines = inventory(machine())
    run(store, machines)
    events = len(store.events())
    assert not any(p.changes for p in plan(machines, store.all()))
    _, driver = run(store, machines)
    assert driver.calls == [] and len(store.events()) == events


def test_failure_stops_that_machine_only(store):
    machines = inventory(machine("web-01"), machine("web-02", port=2202))
    results, driver = run(store, machines, FakeDriver([("web-01", "burn_in")]))
    assert results["web-01"] == Status(Phase.BURN_IN).fail("injected burn_in failure")
    assert results["web-02"] == Status(Phase.READY)
    assert ("web-01", "configure") not in driver.calls


def test_crash_mid_step_resumes_that_step(store):
    class Crash(FakeDriver):
        def configure(self, machine):
            super().configure(machine)
            raise RuntimeError("power cut")

    machines = inventory(machine())
    with pytest.raises(RuntimeError):
        run(store, machines, Crash())
    assert store.get("web-01") == Status(Phase.CONFIGURING)

    results, driver = run(store, machines)
    assert results["web-01"] == Status(Phase.READY)
    assert [a for _, a in driver.calls] == ["configure", "validate"]


def test_removal(store):
    run(store, inventory(machine()))
    results, driver = run(store, inventory(machine(desired="absent")))
    assert results["web-01"] == Status(Phase.DECOMMISSIONED)
    assert driver.calls == [("web-01", "decommission")]


def test_stale_plan_does_no_work(store):
    machines = inventory(machine())
    stale = plan(machines, store.all())
    store.create("web-01")  # another run got there first
    driver = FakeDriver()
    with pytest.raises(StaleState):
        apply(stale, store, driver)
    assert driver.calls == []


def test_driver_error_without_message_still_gets_a_reason(store):
    class Quiet(FakeDriver):
        def provision(self, machine):
            raise DriverError()

    results, _ = run(store, inventory(machine()), Quiet())
    assert results["web-01"].reason == "DriverError"


# --- cli ------------------------------------------------------------------


def test_cli_plan_apply_status(tmp_path, capsys):
    state = tmp_path / "state.db"
    common = ["--inventory", str(REPO / "inventory/machines"), "--state", str(state)]

    assert main(["plan", *common]) == 0
    out = capsys.readouterr().out
    assert "web-01  new -> pending -> provisioning" in out
    assert "2 machine(s) to change" in out
    assert not state.exists()  # planning never writes

    assert main(["apply", *common, "--fail", "db-01:configure"]) == 1
    out = capsys.readouterr().out
    assert "db-01  configuring -> failed  (injected configure failure)" in out
    assert "failed: db-01" in out

    assert main(["plan", *common]) == 0
    out = capsys.readouterr().out
    assert "db-01  failed  failed during configuring" in out
    assert "web-01  ready  up to date" in out


@pytest.mark.parametrize("bad", ["web-01", "web-01:reboot"])
def test_cli_rejects_bad_fail_flag(tmp_path, bad, capsys):
    assert main(["apply", "--state", str(tmp_path / "s.db"), "--fail", bad]) == 2
    assert "--fail" in capsys.readouterr().err
