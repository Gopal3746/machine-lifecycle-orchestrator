"""Configure a machine's OS by running the Ansible playbook in ansible/.

Each run targets one machine, through a generated inventory that connects as
the orchestrator's user and accepts only the host key pinned at provisioning.
A role is idempotent if a second run reports changed=0; check mode reports
what a run would change without changing it, which is how drift is found.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml

from mlo import cloudinit
from mlo.driver import Driver, DriverError, FakeDriver, Finding
from mlo.inventory import Machine
from mlo.lifecycle import Phase

PLAYBOOK_DIR = Path(__file__).resolve().parents[2] / "ansible"

_RECAP = re.compile(
    r"^(?P<host>\S+)\s*:\s*ok=(?P<ok>\d+)\s+changed=(?P<changed>\d+)\s+"
    r"unreachable=(?P<unreachable>\d+)\s+failed=(?P<failed>\d+)",
    re.MULTILINE,
)


@dataclass(frozen=True)
class Recap:
    """The PLAY RECAP counts for one host."""

    ok: int
    changed: int
    unreachable: int
    failed: int


@dataclass(frozen=True)
class RunResult:
    recap: Recap
    output: str


def parse_recap(output: str, host: str) -> Recap | None:
    for match in _RECAP.finditer(output):
        if match["host"] == host:
            return Recap(
                *(int(match[k]) for k in ("ok", "changed", "unreachable", "failed"))
            )
    return None


def _problems(output: str) -> str:
    """The lines saying what went wrong, for an error message."""
    lines = [
        line.strip()
        for line in output.splitlines()
        if line.startswith(("fatal:", "failed:")) or "UNREACHABLE!" in line
    ]
    return " | ".join(lines[-3:]) or output.strip()[-300:]


class AnsibleDriver:
    def __init__(
        self,
        ssh_dir: Path,
        playbook_dir: Path = PLAYBOOK_DIR,
        inner: Driver | None = None,
        run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        timeout: float = 1800.0,
    ):
        self.ssh_dir = ssh_dir
        self.playbook_dir = playbook_dir
        self.inner = inner or FakeDriver()
        self._run = run
        self.timeout = timeout

    def inventory(self, machine: Machine) -> dict:
        ssh_args = (
            "-o StrictHostKeyChecking=yes -o IdentitiesOnly=yes"
            f" -o UserKnownHostsFile={self.ssh_dir / cloudinit.KNOWN_HOSTS}"
        )
        host = {
            "ansible_host": "127.0.0.1",
            "ansible_port": machine.network.ssh_port,
            "ansible_user": cloudinit.USER,
            "ansible_ssh_private_key_file": str(self.ssh_dir / cloudinit.CLIENT_KEY),
            "ansible_ssh_common_args": ssh_args,
            "mlo_role": machine.role,
        }
        return {machine.role: {"hosts": {machine.name: host}}}

    def command(self, inventory: Path, machine: Machine, check: bool) -> list[str]:
        cmd = [
            _ansible_playbook(),
            "-i", str(inventory),
            "--limit", machine.name,
            str(self.playbook_dir / "site.yml"),
        ]  # fmt: skip
        return cmd + (["--check", "--diff"] if check else [])

    def run(self, machine: Machine, check: bool = False) -> RunResult:
        """Run the playbook against one machine. Raise DriverError if it fails."""
        with tempfile.TemporaryDirectory(prefix="mlo-ansible-") as tmp:
            inventory = Path(tmp) / "inventory.yml"
            inventory.write_text(yaml.safe_dump(self.inventory(machine)))
            env = {
                **os.environ,
                "ANSIBLE_CONFIG": str(self.playbook_dir / "ansible.cfg"),
                "ANSIBLE_NOCOLOR": "1",
                # macOS can kill forked Python workers without this.
                "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",
            }
            try:
                result = self._run(
                    self.command(inventory, machine, check),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=self.timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise DriverError(
                    f"ansible: no result after {self.timeout:g}s"
                ) from None
        output = result.stdout + result.stderr
        recap = parse_recap(output, machine.name)
        if result.returncode != 0 or recap is None or recap.failed or recap.unreachable:
            raise DriverError(f"ansible failed: {_problems(output)}")
        return RunResult(recap, output)

    def provision(self, machine: Machine) -> None:
        self.inner.provision(machine)

    def burn_in(self, machine: Machine) -> None:
        self.inner.burn_in(machine)

    def configure(self, machine: Machine) -> None:
        self.run(machine)
        self.inner.configure(machine)

    def validate(self, machine: Machine) -> None:
        self.inner.validate(machine)

    def decommission(self, machine: Machine) -> None:
        self.inner.decommission(machine)

    def inspect(self, machine: Machine) -> list[Finding]:
        """Run the playbook in check mode: anything it would change is drift."""
        try:
            changed = self.run(machine, check=True).recap.changed
        except DriverError as exc:
            return [Finding("config", f"check failed: {exc}", Phase.VALIDATING)]
        findings = []
        if changed:
            detail = f"{changed} setting(s) differ from the playbook"
            findings.append(Finding("config", detail, Phase.CONFIGURING))
        return findings + self.inner.inspect(machine)


def _ansible_playbook() -> str:
    # Prefer the copy installed next to this Python, so an inactive venv works.
    local = Path(sys.executable).parent / "ansible-playbook"
    if local.exists():
        return str(local)
    found = shutil.which("ansible-playbook")
    if found is None:
        raise DriverError("ansible-playbook not found: pip install ansible-core")
    return found
