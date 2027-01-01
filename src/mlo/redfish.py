"""A Redfish client, and a driver that controls machine power through it.

The driver owns what a BMC can do: check the hardware, boot from the network
once, power on, power off. Everything inside the OS (waiting for it to boot,
burn-in, configuration) is handed to another driver.
"""

import base64
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable

from mlo.driver import Driver, DriverError, FakeDriver, Finding
from mlo.inventory import Machine
from mlo.lifecycle import Phase

SYSTEMS = "/redfish/v1/Systems"


class RedfishClient:
    """base_url is the BMC's scheme and host, such as http://127.0.0.1:8000."""

    def __init__(self, base_url: str, username: str, password: str, timeout=10.0):
        if not base_url.startswith(("http://", "https://")):
            raise ValueError(f"{base_url}: expected an http:// or https:// URL")
        self.base_url = base_url.rstrip("/")
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        self._auth = f"Basic {token}"
        self.timeout = timeout
        # Talk to the BMC directly: never through a proxy set in the environment.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method: str, path: str, body: dict | None = None) -> dict | None:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base_url + path, data=data, method=method)
        req.add_header("Authorization", self._auth)
        req.add_header("Accept", "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(req, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise DriverError(
                f"{method} {path}: HTTP {exc.code}: {_message(exc)}"
            ) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise DriverError(f"{method} {path}: cannot reach BMC: {reason}") from None
        try:
            return json.loads(raw) if raw else None
        except json.JSONDecodeError:
            raise DriverError(f"{method} {path}: BMC sent invalid JSON") from None

    def system(self, name: str) -> dict:
        return self.request("GET", f"{SYSTEMS}/{name}")

    def reset(self, system: dict, reset_type: str) -> None:
        # Use the action URL the BMC advertises instead of building one:
        # vendors do not all put it in the same place.
        action = system.get("Actions", {}).get("#ComputerSystem.Reset")
        if not action or "target" not in action:
            raise DriverError(f"{system.get('Id')}: BMC offers no Reset action")
        allowed = action.get("ResetType@Redfish.AllowableValues")
        if allowed is not None and reset_type not in allowed:
            raise DriverError(f"{system.get('Id')}: BMC does not support {reset_type}")
        self.request("POST", action["target"], {"ResetType": reset_type})

    def set_boot_override(self, system: dict, target: str, enabled: str) -> None:
        boot = {
            "BootSourceOverrideTarget": target,
            "BootSourceOverrideEnabled": enabled,
        }
        self.request("PATCH", system["@odata.id"], {"Boot": boot})


def _message(exc: urllib.error.HTTPError) -> str:
    try:
        return json.loads(exc.read())["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return str(exc.reason)


class RedfishDriver:
    def __init__(
        self,
        client: RedfishClient,
        os: Driver | None = None,
        power_timeout: float = 60.0,
        poll: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.client = client
        self.os = os or FakeDriver()
        self.power_timeout, self.poll = power_timeout, poll
        self._clock, self._sleep = clock, sleep

    def provision(self, machine: Machine) -> None:
        system = self.client.system(machine.name)
        _check_hardware(machine, system)
        if system.get("PowerState") != "On":  # else an earlier attempt got this far
            self.client.set_boot_override(system, "Pxe", "Once")  # reinstall the OS
            self.client.reset(system, "On")
            self._wait(machine.name, "On")
        self.os.provision(machine)  # e.g. wait until the OS has booted

    def burn_in(self, machine: Machine) -> None:
        self.os.burn_in(machine)

    def configure(self, machine: Machine) -> None:
        system = self.client.system(machine.name)
        if system.get("PowerState") != "On":
            # Found off (e.g. after a crash): boot the installed OS from its own
            # disk. Never PXE here, which would wipe it.
            self.client.set_boot_override(system, "None", "Disabled")
            self.client.reset(system, "On")
            self._wait(machine.name, "On")
            self.os.provision(machine)  # wait for the OS to come back up
        self.os.configure(machine)

    def validate(self, machine: Machine) -> None:
        system = self.client.system(machine.name)
        _check_hardware(machine, system)
        if system.get("PowerState") != "On":
            raise DriverError(f"power is {system.get('PowerState')}, expected On")
        health = system.get("Status", {}).get("Health")
        if health not in (None, "OK"):
            raise DriverError(f"BMC reports health {health}")
        self.os.validate(machine)

    def decommission(self, machine: Machine) -> None:
        system = self.client.system(machine.name)
        if system.get("PowerState") != "Off":
            self.client.reset(system, "ForceOff")
            self._wait(machine.name, "Off")
        self.os.decommission(machine)

    def inspect(self, machine: Machine) -> list[Finding]:
        try:
            system = self.client.system(machine.name)
        except DriverError as exc:
            return [Finding("unreachable", str(exc), Phase.VALIDATING)]
        findings = []
        try:
            _check_hardware(machine, system)
        except DriverError as exc:
            findings.append(Finding("hardware", str(exc), Phase.VALIDATING))
        if system.get("PowerState") != "On":
            power = system.get("PowerState")
            findings.append(Finding("power", f"power is {power}", Phase.CONFIGURING))
            return findings  # nothing inside a machine that is off can be checked
        return findings + self.os.inspect(machine)

    def _wait(self, name: str, want: str) -> None:
        """Real BMCs change power state asynchronously, so poll until it lands."""
        deadline = self._clock() + self.power_timeout
        while True:
            state = self.client.system(name).get("PowerState")
            if state == want:
                return
            if self._clock() >= deadline:
                raise DriverError(
                    f"power still {state} after {self.power_timeout:g}s, expected {want}"
                )
            self._sleep(self.poll)


def _check_hardware(machine: Machine, system: dict) -> None:
    """Refuse to provision a machine that is not what the inventory describes."""
    hw = machine.hardware
    cpus = system.get("ProcessorSummary", {}).get("Count")
    gib = system.get("MemorySummary", {}).get("TotalSystemMemoryGiB")
    problems = []
    if cpus != hw.cpus:
        problems.append(f"cpus {cpus} != {hw.cpus}")
    if gib is None or abs(gib * 1024 - hw.memory_mb) > 1:
        problems.append(f"memory {gib} GiB != {hw.memory_mb / 1024:g} GiB")
    if problems:
        raise DriverError(f"hardware does not match inventory: {'; '.join(problems)}")
