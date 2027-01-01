"""Boots real VMs. Skipped unless MLO_QEMU_IMAGE points at a cloud image.

    MLO_QEMU_IMAGE=~/vm-images/noble-server-cloudimg-arm64.img \\
        python -m pytest tests/test_qemu_real.py -v
"""

import os
from pathlib import Path

import pytest
from test_reconciler import machine

from mlo.ansible import AnsibleDriver
from mlo.guest import GuestDriver
from mlo.qemu import QemuBackend, QemuConfig

IMAGE = os.environ.get("MLO_QEMU_IMAGE")
pytestmark = pytest.mark.skipif(not IMAGE, reason="set MLO_QEMU_IMAGE to boot a VM")


def test_boot_sign_in_and_power_off(tmp_path):
    backend = QemuBackend(
        tmp_path / "var", QemuConfig.for_host(Path(IMAGE).expanduser())
    )
    vm = machine("web-01", port=2299)  # away from the demo's ports
    backend.start(vm, fresh=True)
    try:
        guest = GuestDriver(backend.ssh_dir, boot_timeout=300)
        guest.provision(vm)  # SSH works and cloud-init has finished
        result = guest.ssh(vm, "hostname && nproc")
        assert result.stdout.split() == ["web-01", "2"]
    finally:
        backend.stop(vm, graceful=True, timeout=60)
    assert not backend.is_running(vm)


def test_configuration_is_idempotent(tmp_path):
    """Configure a web VM twice: the second run, and check mode, change nothing."""
    backend = QemuBackend(
        tmp_path / "var", QemuConfig.for_host(Path(IMAGE).expanduser())
    )
    vm = machine("web-01", port=2298)
    backend.start(vm, fresh=True)
    try:
        guest = GuestDriver(backend.ssh_dir, boot_timeout=300)
        guest.provision(vm)
        ansible = AnsibleDriver(backend.ssh_dir)

        first = ansible.run(vm)
        assert first.recap.changed > 0
        assert ansible.run(vm).recap.changed == 0, "second run changed something"
        assert ansible.run(vm, check=True).recap.changed == 0
        assert ansible.inspect(vm) == []

        # Change a managed file by hand: check mode must notice.
        guest.ssh(vm, "echo 'vm.swappiness = 60' | sudo tee /etc/sysctl.d/60-mlo.conf")
        (finding,) = ansible.inspect(vm)
        assert finding.kind == "config"
        ansible.run(vm)
        assert ansible.inspect(vm) == []

        page = guest.ssh(vm, "curl -s http://127.0.0.1/").stdout
        assert "web-01 (web) is managed by mlo" in page
        assert guest.ssh(vm, "systemctl is-active chrony nginx").stdout.split() == [
            "active",
            "active",
        ]
    finally:
        backend.stop(vm, graceful=True, timeout=60)
