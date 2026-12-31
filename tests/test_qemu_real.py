"""Boots a real VM. Skipped unless MLO_QEMU_IMAGE points at a cloud image.

    MLO_QEMU_IMAGE=~/vm-images/noble-server-cloudimg-arm64.img \\
        python -m pytest tests/test_qemu_real.py -v
"""

import os
from pathlib import Path

import pytest
from test_reconciler import machine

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
