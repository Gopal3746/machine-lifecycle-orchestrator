"""Reach into a booted VM over SSH.

Provisioning is only finished once the OS is up and cloud-init has applied the
seed, so this driver's provision() waits for that. Burn-in and configuration
are still handed to the fake driver until their own commits.
"""

import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from mlo import cloudinit
from mlo.driver import Driver, DriverError, FakeDriver, Finding
from mlo.inventory import Machine
from mlo.lifecycle import Phase

SSH_FAILED = 255  # ssh's own exit code when it cannot connect or sign in


class GuestDriver:
    def __init__(
        self,
        ssh_dir: Path,
        inner: Driver | None = None,
        boot_timeout: float = 300.0,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.ssh_dir = ssh_dir
        self.inner = inner or FakeDriver()
        self.boot_timeout = boot_timeout
        self._run, self._clock, self._sleep = run, clock, sleep

    def ssh_command(self, machine: Machine, command: str) -> list[str]:
        return [
            "ssh",
            "-i", str(self.ssh_dir / cloudinit.CLIENT_KEY),
            "-p", str(machine.network.ssh_port),
            "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes",
            "-o", "ConnectTimeout=5",
            # Accept only the host key we pinned when building the seed.
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.ssh_dir / cloudinit.KNOWN_HOSTS}",
            f"{cloudinit.USER}@127.0.0.1",
            command,
        ]  # fmt: skip

    def ssh(self, machine: Machine, command: str, timeout: float = 60.0):
        return self._run(
            self.ssh_command(machine, command),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def provision(self, machine: Machine) -> None:
        """Wait until SSH works and cloud-init has finished."""
        deadline = self._clock() + self.boot_timeout
        last = "no attempt made"
        while self._clock() < deadline:
            remaining = max(5.0, deadline - self._clock())
            try:
                result = self.ssh(
                    machine, "cloud-init status --wait", timeout=remaining
                )
            except subprocess.TimeoutExpired:
                last = "cloud-init still running"
                continue
            if result.returncode in (0, 2):  # 2: done, with warnings
                self.inner.provision(machine)
                return
            if result.returncode != SSH_FAILED:
                output = (result.stdout + result.stderr).strip()
                raise DriverError(f"cloud-init failed: {output}")
            last = result.stderr.strip() or "ssh could not connect"
            self._sleep(2)
        raise DriverError(f"no SSH after {self.boot_timeout:g}s: {last}")

    def burn_in(self, machine: Machine) -> None:
        self.inner.burn_in(machine)

    def configure(self, machine: Machine) -> None:
        self.inner.configure(machine)

    def validate(self, machine: Machine) -> None:
        result = self.ssh(machine, "true", timeout=30)
        if result.returncode != 0:
            raise DriverError(f"cannot sign in over SSH: {result.stderr.strip()}")
        self.inner.validate(machine)

    def decommission(self, machine: Machine) -> None:
        self.inner.decommission(machine)

    def inspect(self, machine: Machine) -> list[Finding]:
        try:
            result = self.ssh(machine, "true", timeout=30)
        except subprocess.TimeoutExpired:
            return [Finding("ssh", "SSH timed out", Phase.VALIDATING)]
        if result.returncode != 0:
            detail = result.stderr.strip() or "SSH failed"
            return [Finding("ssh", detail, Phase.VALIDATING)]
        return self.inner.inspect(machine)
