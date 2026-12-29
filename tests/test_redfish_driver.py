import threading
from contextlib import closing
from datetime import timedelta

import pytest
import yaml
from test_reconciler import inventory, machine

from mlo.cli import main
from mlo.driver import DriverError
from mlo.lifecycle import Phase, Status
from mlo.reconciler import RetryPolicy, apply, plan
from mlo.redfish import RedfishClient, RedfishDriver
from mlo.redfish_sim import BMC, make_server
from mlo.store import Store

MACHINES = inventory(machine("web-01"), machine("web-02", port=2202))
NOW = RetryPolicy(base=timedelta(0))


@pytest.fixture
def bmc():
    return BMC(MACHINES.values(), "admin", "secret")


@pytest.fixture
def url(bmc):
    server = make_server(bmc)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def driver(url):
    client = RedfishClient(url, "admin", "secret", timeout=2)
    return RedfishDriver(client, power_timeout=1, poll=0, sleep=lambda s: None)


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "state.db")) as s:
        yield s


def run(store, machines, driver):
    plans = plan(machines, store.all(), failed_since=store.updated_at(), policy=NOW)
    return apply(plans, store, driver)


def test_apply_powers_machines_on_through_pxe(store, driver, bmc):
    results = run(store, MACHINES, driver)
    assert results == {name: Status(Phase.READY) for name in MACHINES}
    for system in bmc.systems.values():
        assert (system.power, system.last_boot_source, system.boots) == ("On", "Pxe", 1)


def test_provisioning_twice_does_not_reboot(driver, bmc):
    driver.provision(MACHINES["web-01"])
    driver.provision(MACHINES["web-01"])
    assert bmc.systems["web-01"].boots == 1


def test_removal_powers_off(store, driver, bmc):
    run(store, MACHINES, driver)
    absent = dict(MACHINES, **{"web-01": machine("web-01", desired="absent")})
    assert run(store, absent, driver)["web-01"] == Status(Phase.DECOMMISSIONED)
    assert bmc.systems["web-01"].power == "Off"
    assert bmc.systems["web-02"].power == "On"


def test_bmc_outage_is_retried_once_it_recovers(store, driver, bmc):
    bmc.faults.add("web-01")
    status = run(store, MACHINES, driver)["web-01"]
    assert status.failed_during is Phase.PROVISIONING
    assert "HTTP 503: simulated BMC fault" in status.reason

    bmc.faults.clear()
    assert run(store, MACHINES, driver)["web-01"] == Status(Phase.READY)


def test_hardware_that_differs_from_inventory_is_refused(store, driver, bmc):
    m = MACHINES["web-01"]
    bigger = m.model_copy(
        update={"hardware": m.hardware.model_copy(update={"cpus": 4})}
    )
    status = run(store, inventory(bigger), driver)["web-01"]
    assert "hardware does not match inventory: cpus 2 != 4" in status.reason
    assert bmc.systems["web-01"].power == "Off"  # nothing was powered on


def test_validate_catches_a_machine_powered_off_behind_our_back(store, driver, bmc):
    run(store, MACHINES, driver)
    bmc.systems["web-01"].power = "Off"
    with pytest.raises(DriverError, match="power is Off"):
        driver.validate(MACHINES["web-01"])


def test_wrong_password(url):
    client = RedfishClient(url, "admin", "wrong")
    with pytest.raises(DriverError, match="HTTP 401: sign in required"):
        client.system("web-01")


def test_unknown_system(driver):
    with pytest.raises(DriverError, match="HTTP 404"):
        driver.provision(machine("nope-01"))


def test_unreachable_bmc(bmc):
    server = make_server(bmc)
    port = server.server_port
    server.server_close()  # nothing listens here now
    with pytest.raises(DriverError, match="cannot reach BMC"):
        RedfishClient(f"http://127.0.0.1:{port}", "a", "b").system("web-01")


def test_power_wait_gives_up_at_the_timeout():
    class Stuck:
        def system(self, name):
            return {"PowerState": "Off"}

    now = [0.0]
    driver = RedfishDriver(
        Stuck(),
        power_timeout=5,
        poll=1,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )
    with pytest.raises(DriverError, match="power still Off after 5s"):
        driver._wait("web-01", "On")
    assert now[0] == 5


def test_client_rejects_a_url_without_scheme():
    with pytest.raises(ValueError):
        RedfishClient("127.0.0.1:8000", "a", "b")


def test_cli_apply_with_redfish(url, tmp_path, monkeypatch, capsys, bmc):
    monkeypatch.setenv("MLO_BMC_PASSWORD", "secret")
    inv = tmp_path / "inventory"
    inv.mkdir()
    for m in MACHINES.values():
        (inv / f"{m.name}.yaml").write_text(yaml.safe_dump(m.model_dump(mode="json")))
    args = [
        "apply",
        "--driver",
        "redfish",
        "--bmc-url",
        url,
        "--inventory",
        str(inv),
        "--state",
        str(tmp_path / "s.db"),
    ]
    assert main(args) == 0
    assert "all machines match the inventory" in capsys.readouterr().out
    assert bmc.systems["web-02"].power == "On"


def test_cli_fail_flag_needs_the_fake_driver(tmp_path, capsys):
    args = [
        "apply",
        "--driver",
        "redfish",
        "--fail",
        "web-01:provision",
        "--state",
        str(tmp_path / "s.db"),
    ]
    assert main(args) == 2
    assert "--fail works only with --driver fake" in capsys.readouterr().err
