import subprocess
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from test_ansible import fake_run, recap
from test_reconciler import inventory, machine

from mlo.ansible import AnsibleDriver
from mlo.cli import main
from mlo.driver import DriverError, FakeDriver, Finding
from mlo.guest import GuestDriver
from mlo.lifecycle import Phase, Status
from mlo.reconciler import RetryPolicy, apply, inspect, plan
from mlo.redfish import RedfishClient, RedfishDriver
from mlo.redfish_sim import BMC, make_server
from mlo.store import Store

WEB = machine("web-01")
READY = Status(Phase.READY)
NOW = RetryPolicy(base=timedelta(0))
CONFIG = Finding("config", "2 setting(s) differ", Phase.CONFIGURING)
HARDWARE = Finding("hardware", "cpus 2 != 4", Phase.VALIDATING)


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "state.db")) as s:
        yield s


def run(store, machines, driver):
    statuses = store.all()
    plans = plan(
        machines,
        statuses,
        failed_since=store.updated_at(),
        policy=NOW,
        findings=inspect(machines, statuses, driver),
    )
    return apply(plans, store, driver)


# --- planning -------------------------------------------------------------


@pytest.mark.parametrize(
    "found,steps",
    [
        ([CONFIG], (Phase.CONFIGURING, Phase.VALIDATING, Phase.READY)),
        ([HARDWARE], (Phase.VALIDATING, Phase.READY)),
        ([HARDWARE, CONFIG], (Phase.CONFIGURING, Phase.VALIDATING, Phase.READY)),
    ],
)
def test_repair_route(found, steps):
    (p,) = plan(inventory(WEB), {"web-01": READY}, findings={"web-01": found})
    assert p.steps == steps and Phase.BURN_IN not in p.steps
    assert p.drift == tuple(f"{f.kind}: {f.detail}" for f in found)


def test_findings_are_ignored_for_machines_that_are_not_ready():
    failed = Status(Phase.BURN_IN).fail("x")
    (p,) = plan(inventory(WEB), {"web-01": failed}, findings={"web-01": [CONFIG]})
    assert p.drift == ()


# --- inspect --------------------------------------------------------------


def test_only_ready_machines_meant_to_stay_ready_are_inspected():
    machines = inventory(
        machine("web-01"),
        machine("web-02", port=2202),
        machine("web-03", desired="absent", port=2203),
    )
    statuses = {"web-01": READY, "web-02": Status(Phase.CONFIGURING), "web-03": READY}
    driver = FakeDriver()
    assert inspect(machines, statuses, driver) == {}
    assert driver.calls == [("web-01", "inspect")]


def test_driver_error_during_inspection_is_a_finding():
    class Broken(FakeDriver):
        def inspect(self, machine):
            raise DriverError("BMC timed out")

    found = inspect(inventory(WEB), {"web-01": READY}, Broken())
    assert found == {
        "web-01": [Finding("unreachable", "BMC timed out", Phase.VALIDATING)]
    }


# --- repair ---------------------------------------------------------------


def test_config_drift_is_repaired_without_burn_in(store):
    run(store, inventory(WEB), FakeDriver())
    driver = FakeDriver(drift=[("web-01", "config")])
    assert run(store, inventory(WEB), driver)["web-01"] == READY
    assert [a for _, a in driver.calls] == ["inspect", "configure", "validate"]
    (event,) = [e for e in store.events("web-01") if e["from_phase"] == "ready"]
    assert event["reason"] == "drift: config: injected config drift"
    assert inspect(inventory(WEB), store.all(), driver) == {}  # now clean


def test_unfixable_drift_fails_visibly(store):
    class WrongHardware(FakeDriver):
        def validate(self, machine):
            super().validate(machine)
            raise DriverError("hardware does not match inventory")

    run(store, inventory(WEB), FakeDriver())
    driver = WrongHardware(drift=[("web-01", "hardware")])
    status = run(store, inventory(WEB), driver)["web-01"]
    assert (status.phase, status.failed_during) == (Phase.FAILED, Phase.VALIDATING)


def test_unknown_drift_kind_is_rejected():
    with pytest.raises(ValueError, match="nonsense"):
        FakeDriver(drift=[("web-01", "nonsense")])


# --- drivers --------------------------------------------------------------


def test_ansible_check_mode_finds_config_drift():
    drifted = AnsibleDriver(Path("/k"), run=fake_run(recap(changed=2)))
    assert drifted.inspect(WEB) == [
        Finding("config", "2 setting(s) differ from the playbook", Phase.CONFIGURING)
    ]
    assert AnsibleDriver(Path("/k"), run=fake_run(recap())).inspect(WEB) == []
    broken = AnsibleDriver(Path("/k"), run=fake_run("ERROR! boom", code=1))
    (finding,) = broken.inspect(WEB)
    assert finding.repair is Phase.VALIDATING


def test_guest_without_ssh_needs_revalidation():
    def no_ssh(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 255, "", "Connection refused")

    (finding,) = GuestDriver(Path("/k"), run=no_ssh).inspect(WEB)
    assert (finding.kind, finding.detail) == ("ssh", "Connection refused")


@pytest.fixture
def redfish():
    machines = inventory(WEB)
    bmc = BMC(machines.values(), "admin", "pw")
    server = make_server(bmc)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    client = RedfishClient(f"http://127.0.0.1:{server.server_port}", "admin", "pw")
    yield bmc, RedfishDriver(client, poll=0, sleep=lambda s: None)
    server.shutdown()
    server.server_close()


def test_redfish_finds_power_and_hardware_drift(redfish):
    bmc, driver = redfish
    driver.provision(WEB)
    assert driver.inspect(WEB) == []

    bmc.systems["web-01"].power = "Off"
    assert [f.kind for f in driver.inspect(WEB)] == ["power"]

    bigger = WEB.model_copy(
        update={"hardware": WEB.hardware.model_copy(update={"cpus": 4})}
    )
    kinds = [f.kind for f in driver.inspect(bigger)]
    assert kinds == ["hardware", "power"]


def test_redfish_configure_boots_from_disk_not_the_network(redfish):
    bmc, driver = redfish
    driver.provision(WEB)
    system = bmc.systems["web-01"]
    system.power = "Off"
    driver.configure(WEB)
    assert (system.power, system.boots, system.last_boot_source) == ("On", 2, "Hdd")


def test_redfish_validate_checks_hardware(redfish):
    _, driver = redfish
    driver.provision(WEB)
    bigger = WEB.model_copy(
        update={"hardware": WEB.hardware.model_copy(update={"cpus": 4})}
    )
    with pytest.raises(DriverError, match="cpus 2 != 4"):
        driver.validate(bigger)


def test_killed_vm_comes_back_with_its_disk(fake_backend, tmp_path):
    """Kill a running VM: the next apply boots it from its existing disk."""
    machines = inventory(WEB)
    bmc = BMC(machines.values(), "admin", "pw", backend=fake_backend)
    server = make_server(bmc)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    client = RedfishClient(f"http://127.0.0.1:{server.server_port}", "admin", "pw")
    driver = RedfishDriver(client, poll=0.05)
    disk = fake_backend.vm_dir("web-01") / "disk.qcow2"
    try:
        with closing(Store(tmp_path / "state.db")) as store:
            run(store, machines, driver)
            disk.write_text("installed OS and data")
            fake_backend.stop(WEB, graceful=False)  # a crash

            assert run(store, machines, driver)["web-01"] == READY
            assert fake_backend.is_running(WEB)
            assert disk.read_text() == "installed OS and data"  # not reinstalled
    finally:
        server.shutdown()
        server.server_close()


# --- cli ------------------------------------------------------------------


def test_cli_plan_detailed_exitcode(tmp_path, capsys):
    common = ["--state", str(tmp_path / "s.db")]
    assert main(["apply", *common]) == 0
    assert main(["plan", *common, "--detailed-exitcode"]) == 0
    drift = ["--drift", "web-01:config"]
    assert main(["plan", *common, *drift, "--detailed-exitcode"]) == 2
    assert main(["plan", *common, *drift]) == 0  # only with the flag
    out = capsys.readouterr().out
    assert "[drift: config: injected config drift]" in out


@pytest.mark.parametrize(
    "args,message",
    [
        (["--drift", "web-01"], "expected MACHINE:DRIFT"),
        (["--drift", "web-01:nonsense"], "--drift: unknown drift kind"),
        (["--driver", "redfish", "--drift", "web-01:power"], "only with --driver fake"),
    ],
)
def test_cli_rejects_bad_drift_flags(tmp_path, capsys, args, message):
    assert main(["plan", "--state", str(tmp_path / "s.db"), *args]) == 2
    assert message in capsys.readouterr().err


def test_validation_failure_is_retried_through_configuring(store):
    class OffUntilConfigured(FakeDriver):
        powered = False

        def configure(self, machine):
            super().configure(machine)
            self.powered = True

        def validate(self, machine):
            super().validate(machine)
            if not self.powered:
                raise DriverError("power is Off")

    run(store, inventory(WEB), FakeDriver())
    driver = OffUntilConfigured(drift=[("web-01", "hardware")])  # -> validating
    assert (
        run(store, inventory(WEB), driver)["web-01"].failed_during is Phase.VALIDATING
    )
    assert run(store, inventory(WEB), driver)["web-01"] == READY
    assert [a for _, a in driver.calls][-3:] == ["validate", "configure", "validate"]


def test_bmc_outage_then_recovery(redfish, store):
    """The BMC goes away, then comes back with the machine off."""
    bmc, driver = redfish
    machines = inventory(WEB)
    run(store, machines, driver)
    system = bmc.systems["web-01"]

    # Outage: every Redfish call fails, so the machine fails validation.
    real = driver.client.system
    driver.client.system = lambda name: (_ for _ in ()).throw(DriverError("refused"))
    status = run(store, machines, driver)["web-01"]
    assert (status.phase, status.failed_during) == (Phase.FAILED, Phase.VALIDATING)

    # Back, but the machine lost power meanwhile: the retry powers it on.
    driver.client.system = real
    system.power = "Off"
    assert run(store, machines, driver)["web-01"] == READY
    assert (system.power, system.last_boot_source) == ("On", "Hdd")


def test_detailed_exitcode_counts_failed_machines(tmp_path, capsys):
    common = ["--state", str(tmp_path / "s.db")]
    assert main(["apply", *common, "--fail", "web-01:burn_in"]) == 1
    # Not yet due for a retry, so nothing would change, but it is not done.
    assert main(["plan", *common, "--detailed-exitcode"]) == 2
    assert "1 machine(s) failed" in capsys.readouterr().out
