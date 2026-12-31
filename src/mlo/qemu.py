"""Run each machine as a QEMU virtual machine.

Each VM has a directory holding a copy-on-write disk (an overlay on the shared
cloud image, so the image itself is never changed), its cloud-init seed and
its console log. QEMU runs in the background, so VMs outlive the process that
started them. QMP, QEMU's JSON control protocol, is how we ask whether a VM
is running and tell it to stop.
"""

import hashlib
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from mlo import cloudinit
from mlo.inventory import Machine


class QemuError(RuntimeError):
    """QEMU or qemu-img failed."""


@dataclass(frozen=True)
class QemuConfig:
    image: Path
    binary: str
    machine: str
    accel: str
    cpu: str
    firmware: Path | None = None
    qemu_img: str = "qemu-img"

    @classmethod
    def for_host(cls, image: Path) -> "QemuConfig":
        """Pick QEMU settings for this computer. The image must match its CPU."""
        arch = platform.machine().lower()
        if arch in ("arm64", "aarch64"):
            binary, machine_type = "qemu-system-aarch64", "virt"
            firmware = _find_firmware(binary)  # ARM VMs boot through UEFI
        elif arch in ("x86_64", "amd64"):
            binary, machine_type, firmware = "qemu-system-x86_64", "q35", None
        else:
            raise QemuError(f"unsupported host architecture: {arch}")

        if platform.system() == "Darwin":
            accel, cpu = "hvf", "host"  # macOS Hypervisor.framework
        elif os.access("/dev/kvm", os.R_OK | os.W_OK):
            accel, cpu = "kvm", "host"
        else:
            accel, cpu = "tcg", "max"  # pure emulation: works anywhere, slowly
        return cls(image, binary, machine_type, accel, cpu, firmware)


def _find_firmware(binary: str) -> Path:
    exe = shutil.which(binary)
    if exe is None:
        raise QemuError(f"{binary} not found: install QEMU (brew install qemu)")
    prefix = Path(exe).resolve().parent.parent  # Homebrew: .../Cellar/qemu/<ver>
    candidates = [
        prefix / "share/qemu/edk2-aarch64-code.fd",
        Path("/usr/share/qemu/edk2-aarch64-code.fd"),
        Path("/usr/share/qemu-efi-aarch64/QEMU_EFI.fd"),  # Debian and Ubuntu
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise QemuError(f"no aarch64 UEFI firmware found for {exe}")


class QemuBackend:
    """Starts, stops and inspects one VM per machine, under root (e.g. var/)."""

    def __init__(self, root: Path, config: QemuConfig, start_timeout: float = 10.0):
        self.root = root.resolve()
        self.config = config
        self.ssh_dir = self.root / "ssh"
        self.start_timeout = start_timeout
        self.socket_dir = _socket_dir(self.root)

    def vm_dir(self, name: str) -> Path:
        return self.root / "vms" / name

    def qmp_path(self, name: str) -> Path:
        return self.socket_dir / f"{name}.qmp"

    def start(self, machine: Machine, fresh: bool) -> None:
        """Boot the VM. fresh=True reinstalls: a new disk and a new seed."""
        if self.is_running(machine):
            return
        vm = self.vm_dir(machine.name)
        vm.mkdir(parents=True, exist_ok=True)
        disk, seed = vm / "disk.qcow2", vm / "seed.iso"
        if fresh or not disk.exists():
            if not self.config.image.is_file():
                raise QemuError(f"{self.config.image}: base image not found")
            disk.unlink(missing_ok=True)
            seed.unlink(missing_ok=True)
            self._run(
                [
                    self.config.qemu_img, "create", "-q", "-f", "qcow2",
                    "-F", "qcow2", "-b", str(self.config.image.resolve()),
                    str(disk), f"{machine.hardware.disk_gb}G",
                ]
            )  # fmt: skip
        if not seed.exists():
            cloudinit.write_seed(seed, machine, self.ssh_dir)
        (vm / "console.log").unlink(missing_ok=True)
        self._run(self.command(machine))  # returns once QEMU has daemonized
        deadline = time.monotonic() + self.start_timeout
        while not self.is_running(machine):
            if time.monotonic() > deadline:
                raise QemuError(
                    f"{machine.name} did not start: {self._console_tail(vm)}"
                )
            time.sleep(0.1)

    def stop(self, machine: Machine, graceful: bool, timeout: float = 60.0) -> None:
        """Power off. graceful=True asks the OS to shut down first."""
        if not self.is_running(machine):
            return
        pid = self._pid(machine.name)
        if graceful:
            _qmp(self.qmp_path(machine.name), "system_powerdown")
            deadline = time.monotonic() + timeout
            while self.is_running(machine) and time.monotonic() < deadline:
                time.sleep(0.5)
        if self.is_running(machine):
            try:
                _qmp(self.qmp_path(machine.name), "quit")
            except OSError:
                pass  # it exited on its own just now
        _wait_exit(pid)

    def is_running(self, machine: Machine) -> bool:
        try:
            _qmp(self.qmp_path(machine.name), "query-status", timeout=2)
        except (OSError, QemuError):
            return False  # no socket, or nothing listening on it
        return True

    def command(self, machine: Machine) -> list[str]:
        vm, hw, net = self.vm_dir(machine.name), machine.hardware, machine.network
        paths = [
            vm / "disk.qcow2",
            vm / "seed.iso",
            vm / "console.log",
            vm / "qemu.pid",
        ]
        paths += [self.qmp_path(machine.name), self.config.firmware]
        for path in paths:
            if path is not None and "," in str(path):
                raise QemuError(f"{path}: QEMU options cannot contain commas")
        cmd = [
            self.config.binary,
            "-name", machine.name,
            "-machine", self.config.machine,
            "-accel", self.config.accel,
            "-cpu", self.config.cpu,
            "-smp", str(hw.cpus),
            "-m", str(hw.memory_mb),
            "-drive", f"if=virtio,format=qcow2,file={vm / 'disk.qcow2'}",
            "-drive", f"if=virtio,format=raw,readonly=on,file={vm / 'seed.iso'}",
            # SSH reaches the VM through a port on 127.0.0.1 only.
            "-netdev", f"user,id=net0,hostfwd=tcp:127.0.0.1:{net.ssh_port}-:22",
            "-device", f"virtio-net-pci,netdev=net0,mac={net.mac}",
            "-device", "virtio-rng-pci",
            "-display", "none",
            "-monitor", "none",
            "-serial", f"file:{vm / 'console.log'}",
            "-qmp", f"unix:{self.qmp_path(machine.name)},server=on,wait=off",
            "-pidfile", str(vm / "qemu.pid"),
            "-daemonize",
        ]  # fmt: skip
        if self.config.firmware is not None:
            cmd += ["-bios", str(self.config.firmware)]
        return cmd

    def _pid(self, name: str) -> int | None:
        try:
            return int((self.vm_dir(name) / "qemu.pid").read_text().strip())
        except (OSError, ValueError):
            return None

    def _run(self, cmd: list[str]) -> None:
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=60, check=False
            )
        except FileNotFoundError:
            raise QemuError(f"{cmd[0]} not found: install QEMU") from None
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise QemuError(f"{Path(cmd[0]).name} failed: {detail}")

    @staticmethod
    def _console_tail(vm: Path) -> str:
        try:
            lines = (vm / "console.log").read_text(errors="replace").splitlines()
        except OSError:
            return "no console output"
        return " | ".join(lines[-5:]) or "no console output"


def _socket_dir(root: Path) -> Path:
    """A short, private directory for QMP sockets.

    macOS limits socket paths to 104 bytes, which paths under the repo can
    exceed. Anyone who can connect to a QMP socket controls that VM, so the
    directory must belong to us and be closed to everyone else.
    """
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:10]
    path = Path("/tmp") / f"mlo-{os.getuid()}-{digest}"
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise QemuError(f"{path} must be a directory only you can access")
    return path


def _qmp(path: Path, command: str, timeout: float = 5.0):
    """Run one QMP command and return its result."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        stream = sock.makefile("rwb")
        _reply(stream, greeting=True)
        for execute in ("qmp_capabilities", command):
            stream.write(json.dumps({"execute": execute}).encode() + b"\n")
            stream.flush()
            try:
                result = _reply(stream)
            except ConnectionError:
                if execute == "quit":
                    return None  # QEMU may close the socket before replying
                raise
        return result


def _reply(stream, greeting=False):
    while True:
        line = stream.readline()
        if not line:
            raise ConnectionError("QMP connection closed")
        message = json.loads(line)
        if greeting and "QMP" in message:
            return message
        if "error" in message:
            raise QemuError(message["error"].get("desc", "QMP error"))
        if "return" in message:
            return message["return"]
        # Anything else is an asynchronous event: skip it.


def _wait_exit(pid: int | None, timeout: float = 10.0) -> None:
    """Wait for QEMU to exit so its disk is released; kill it if it hangs."""
    if pid is None:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return  # the pid now belongs to someone else's process
        time.sleep(0.1)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
