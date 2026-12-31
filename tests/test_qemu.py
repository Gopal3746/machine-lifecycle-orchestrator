import json
import threading

import pytest
from test_reconciler import inventory, machine

from mlo.lifecycle import Phase, Status
from mlo.qemu import QemuConfig, QemuError
from mlo.reconciler import apply, plan
from mlo.redfish import RedfishClient, RedfishDriver
from mlo.redfish_sim import BMC, make_server
from mlo.store import Store

WEB = machine("web-01")


def launches(backend, name="web-01"):
    path = backend.vm_dir(name) / "launches.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_command_line(fake_backend):
    cmd = fake_backend.command(WEB)
    text = " ".join(cmd)
    assert "-smp 2 -m 1024" in text
    assert "hostfwd=tcp:127.0.0.1:2201-:22" in text  # loopback only
    assert "mac=52:54:00:00:00:01" in text
    assert cmd[-2:] == ["-bios", str(fake_backend.config.firmware)]
    assert "-daemonize" in cmd


def test_fresh_start_makes_disk_and_seed(fake_backend):
    fake_backend.start(WEB, fresh=True)
    assert fake_backend.is_running(WEB)
    vm = fake_backend.vm_dir("web-01")
    disk_args = json.loads((vm / "disk.qcow2").read_text())
    assert disk_args[-1] == "10G"
    assert disk_args[disk_args.index("-b") + 1] == str(fake_backend.config.image)
    assert (vm / "seed.iso").stat().st_mode & 0o777 == 0o600


def test_start_is_idempotent(fake_backend):
    fake_backend.start(WEB, fresh=True)
    fake_backend.start(WEB, fresh=True)
    assert len(launches(fake_backend)) == 1


def test_force_stop(fake_backend):
    fake_backend.start(WEB, fresh=True)
    fake_backend.stop(WEB, graceful=False)
    assert not fake_backend.is_running(WEB)
    fake_backend.stop(WEB, graceful=False)  # already off: no error


def test_graceful_stop_falls_back_to_force(fake_backend, monkeypatch):
    monkeypatch.setenv("FAKE_QEMU_STUBBORN", "1")
    fake_backend.start(WEB, fresh=True)
    fake_backend.stop(WEB, graceful=True, timeout=0.5)
    assert not fake_backend.is_running(WEB)


def test_restart_keeps_the_disk_unless_fresh(fake_backend):
    disk = fake_backend.vm_dir("web-01") / "disk.qcow2"
    fake_backend.start(WEB, fresh=True)
    fake_backend.stop(WEB, graceful=False)
    disk.write_text("installed OS")
    fake_backend.start(WEB, fresh=False)
    assert disk.read_text() == "installed OS"
    fake_backend.stop(WEB, graceful=False)
    fake_backend.start(WEB, fresh=True)
    assert disk.read_text() != "installed OS"


def test_failed_start_reports_qemu_error(fake_backend, monkeypatch):
    monkeypatch.setenv("FAKE_QEMU_FAIL", "1")
    with pytest.raises(QemuError, match="failed to initialize hvf"):
        fake_backend.start(WEB, fresh=True)


def test_missing_base_image(fake_backend):
    fake_backend.config.image.unlink()
    with pytest.raises(QemuError, match="base image not found"):
        fake_backend.start(WEB, fresh=True)


def test_socket_directory_is_private(fake_backend):
    assert fake_backend.socket_dir.stat().st_mode & 0o777 == 0o700
    assert len(str(fake_backend.qmp_path("web-01"))) < 104  # macOS limit


def test_comma_in_path_is_refused(fake_backend, tmp_path):
    from dataclasses import replace

    fake_backend.config = replace(fake_backend.config, firmware=tmp_path / "a,b.fd")
    with pytest.raises(QemuError, match="commas"):
        fake_backend.command(WEB)


@pytest.mark.parametrize(
    "arch,system,kvm,expected",
    [
        ("arm64", "Darwin", False, ("qemu-system-aarch64", "hvf", "host")),
        ("x86_64", "Linux", True, ("qemu-system-x86_64", "kvm", "host")),
        ("x86_64", "Linux", False, ("qemu-system-x86_64", "tcg", "max")),
    ],
)
def test_host_detection(monkeypatch, tmp_path, arch, system, kvm, expected):
    monkeypatch.setattr("platform.machine", lambda: arch)
    monkeypatch.setattr("platform.system", lambda: system)
    monkeypatch.setattr("os.access", lambda path, mode: kvm)
    monkeypatch.setattr("mlo.qemu._find_firmware", lambda binary: tmp_path / "fw")
    config = QemuConfig.for_host(tmp_path / "image")
    assert (config.binary, config.accel, config.cpu) == expected


def test_redfish_provisioning_boots_real_processes(fake_backend, tmp_path):
    """The whole stack: reconciler -> Redfish driver -> HTTP -> BMC -> QEMU."""
    machines = inventory(WEB, machine("web-02", port=2202))
    bmc = BMC(machines.values(), "admin", "pw", backend=fake_backend)
    server = make_server(bmc)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    client = RedfishClient(f"http://127.0.0.1:{server.server_port}", "admin", "pw")
    driver = RedfishDriver(client, poll=0.05)
    store = Store(tmp_path / "state.db")
    try:
        results = apply(plan(machines, store.all()), store, driver)
        assert results == {name: Status(Phase.READY) for name in machines}
        assert all(fake_backend.is_running(m) for m in machines.values())

        # Kill a VM behind the orchestrator's back: the BMC reports the truth.
        fake_backend.stop(WEB, graceful=False)
        assert client.system("web-01")["PowerState"] == "Off"

        absent = dict(machines, **{"web-02": machine("web-02", "absent", 2202)})
        results = apply(plan(absent, store.all()), store, driver)
        assert results["web-02"] == Status(Phase.DECOMMISSIONED)
        assert not fake_backend.is_running(machines["web-02"])
    finally:
        store.close()
        server.shutdown()
        server.server_close()
