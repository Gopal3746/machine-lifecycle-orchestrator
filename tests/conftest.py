import shutil
import stat
import sys
from pathlib import Path

import pytest
from test_reconciler import machine

from mlo.qemu import QemuBackend, QemuConfig

FAKES = Path(__file__).parent / "fakes"


def _wrapper(directory: Path, name: str, script: str) -> str:
    path = directory / name
    path.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKES / script} "$@"\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.fixture
def fake_backend(tmp_path):
    """A QemuBackend that runs the fake QEMU in tests/fakes."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    image = tmp_path / "base.img"
    image.write_text("pretend cloud image")
    config = QemuConfig(
        image=image,
        binary=_wrapper(bin_dir, "qemu-system", "qemu_system.py"),
        machine="virt",
        accel="tcg",
        cpu="max",
        firmware=tmp_path / "edk2.fd",
        qemu_img=_wrapper(bin_dir, "qemu-img", "qemu_img.py"),
    )
    backend = QemuBackend(tmp_path / "var", config, start_timeout=5)
    yield backend
    for qmp in backend.socket_dir.glob("*.qmp"):  # stop anything left running
        backend.stop(machine(qmp.stem), graceful=False)
    shutil.rmtree(backend.socket_dir, ignore_errors=True)
