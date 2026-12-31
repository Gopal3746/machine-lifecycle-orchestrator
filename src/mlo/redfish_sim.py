"""A small simulated Redfish service.

Redfish is the DMTF's REST API for managing servers through their BMC
(baseboard management controller), the chip that can power a machine on or
off and choose its boot device even when the OS is down.

This covers only what the orchestrator needs: list systems, read hardware and
power state, power actions, and a boot override. State lives in memory. A
later commit connects power actions to real QEMU processes.
"""

import base64
import binascii
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol

from mlo.inventory import Machine

ROOT = "/redfish/v1"
RESET_TYPES = ("On", "ForceOff", "GracefulShutdown", "ForceRestart")
BOOT_TARGETS = ("None", "Pxe", "Hdd", "Cd")
BOOT_ENABLED = ("Disabled", "Once", "Continuous")


class RedfishError(Exception):
    """An error response, in Redfish's error format."""

    def __init__(self, status: int, message_id: str, message: str):
        super().__init__(message)
        self.status = status
        self.body = {
            "error": {
                "code": f"Base.1.0.{message_id}",
                "message": message,
                "@Message.ExtendedInfo": [
                    {"MessageId": f"Base.1.0.{message_id}", "Message": message}
                ],
            }
        }


class PowerBackend(Protocol):
    """Something that really runs the machine, such as QemuBackend."""

    def start(self, machine: Machine, fresh: bool) -> None: ...
    def stop(self, machine: Machine, graceful: bool) -> None: ...
    def is_running(self, machine: Machine) -> bool: ...


class SimulatedSystem:
    """One system's BMC. With a backend, power state is the backend's real state."""

    def __init__(self, machine: Machine, backend: PowerBackend | None = None):
        self.machine, self.backend = machine, backend
        self._power = "Off"
        self.boot_target, self.boot_enabled = "None", "Disabled"
        self.last_boot_source: str | None = None
        self.boots = 0

    @property
    def power(self) -> str:
        if self.backend is None:
            return self._power
        # Ask every time: a VM can crash or be killed without the BMC's help.
        return "On" if self.backend.is_running(self.machine) else "Off"

    @power.setter
    def power(self, value: str) -> None:
        self._power = value

    def reset(self, reset_type: str) -> None:
        if reset_type == "On":
            if self.power == "Off":  # already on: nothing to do, not an error
                self._boot()
        elif reset_type in ("ForceOff", "GracefulShutdown"):
            self._power_off(graceful=reset_type == "GracefulShutdown")
        elif self.power == "Off":  # ForceRestart
            raise RedfishError(
                409, "GeneralError", "cannot restart a system that is off"
            )
        else:
            self._power_off(graceful=False)
            self._boot()

    def _power_off(self, graceful: bool) -> None:
        if self.backend is not None:
            self._call(self.backend.stop, self.machine, graceful)
        self._power = "Off"

    def _boot(self) -> None:
        overridden = self.boot_enabled != "Disabled" and self.boot_target != "None"
        source = self.boot_target if overridden else "Hdd"
        if self.backend is not None:
            # A network (PXE) boot is how a real machine gets a fresh OS install.
            self._call(self.backend.start, self.machine, source == "Pxe")
        self._power = "On"
        self.boots += 1
        self.last_boot_source = source
        if self.boot_enabled == "Once":  # a one-time override is used up
            self.boot_enabled, self.boot_target = "Disabled", "None"

    def _call(self, action, *args) -> None:
        try:
            action(*args)
        except (OSError, RuntimeError) as exc:
            raise RedfishError(500, "GeneralError", str(exc)) from None

    def resource(self) -> dict:
        hw, uri = self.machine.hardware, f"{ROOT}/Systems/{self.machine.name}"
        return {
            "@odata.id": uri,
            "@odata.type": "#ComputerSystem.v1_10_0.ComputerSystem",
            "Id": self.machine.name,
            "Name": self.machine.name,
            "SystemType": "Virtual",
            "PowerState": self.power,
            "Status": {"State": "Enabled", "Health": "OK"},
            "ProcessorSummary": {"Count": hw.cpus},
            "MemorySummary": {"TotalSystemMemoryGiB": hw.memory_mb / 1024},
            "Boot": {
                "BootSourceOverrideTarget": self.boot_target,
                "BootSourceOverrideEnabled": self.boot_enabled,
                "BootSourceOverrideTarget@Redfish.AllowableValues": list(BOOT_TARGETS),
            },
            "Actions": {
                "#ComputerSystem.Reset": {
                    "target": f"{uri}/Actions/ComputerSystem.Reset",
                    "ResetType@Redfish.AllowableValues": list(RESET_TYPES),
                }
            },
        }


class BMC:
    """The simulated service. One lock serializes requests, as many real BMCs do.

    faults: names of systems whose actions fail with 503, for testing retries.
    """

    def __init__(self, machines, username: str, password: str, faults=(), backend=None):
        self.systems = {m.name: SimulatedSystem(m, backend) for m in machines}
        unknown = set(faults) - self.systems.keys()
        if unknown:
            raise ValueError(f"unknown system(s): {', '.join(sorted(unknown))}")
        self.faults = set(faults)
        self._credentials = f"{username}:{password}".encode()
        self._lock = threading.Lock()

    def handle(self, method: str, path: str, body: bytes, auth: str | None):
        """Return (HTTP status, JSON body or None)."""
        path = path.split("?", 1)[0].rstrip("/") or "/"
        try:
            # The service root is readable without signing in, as the spec says.
            if not (method == "GET" and path == ROOT) and not self._authorized(auth):
                raise RedfishError(401, "InsufficientPrivilege", "sign in required")
            with self._lock:
                return self._route(method, path, body)
        except RedfishError as exc:
            return exc.status, exc.body

    def _authorized(self, header: str | None) -> bool:
        scheme, _, encoded = (header or "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            given = base64.b64decode(encoded, validate=True)
        except binascii.Error:
            return False
        return hmac.compare_digest(given, self._credentials)  # constant time

    def _route(self, method: str, path: str, body: bytes):
        routes = {
            ROOT: {"GET": self._root},
            f"{ROOT}/Systems": {"GET": self._collection},
        }
        for name, system in self.systems.items():
            uri = f"{ROOT}/Systems/{name}"
            routes[uri] = {
                "GET": lambda s=system: (200, s.resource()),
                "PATCH": lambda s=system: self._patch(s, _json(body)),
            }
            routes[f"{uri}/Actions/ComputerSystem.Reset"] = {
                "POST": lambda s=system: self._reset(s, _json(body)),
            }
        if path not in routes:
            raise RedfishError(404, "ResourceMissingAtURI", f"{path} does not exist")
        handler = routes[path].get(method)
        if handler is None:
            raise RedfishError(
                405, "GeneralError", f"{method} is not allowed on {path}"
            )
        return handler()

    def _root(self):
        return 200, {
            "@odata.id": ROOT,
            "@odata.type": "#ServiceRoot.v1_5_0.ServiceRoot",
            "Id": "RootService",
            "Name": "Simulated Redfish Service",
            "RedfishVersion": "1.6.0",
            "Systems": {"@odata.id": f"{ROOT}/Systems"},
        }

    def _collection(self):
        members = [{"@odata.id": f"{ROOT}/Systems/{n}"} for n in sorted(self.systems)]
        return 200, {
            "@odata.id": f"{ROOT}/Systems",
            "@odata.type": "#ComputerSystemCollection.ComputerSystemCollection",
            "Name": "Computer System Collection",
            "Members": members,
            "Members@odata.count": len(members),
        }

    def _reset(self, system: SimulatedSystem, body: dict):
        if system.machine.name in self.faults:
            raise RedfishError(503, "GeneralError", "simulated BMC fault")
        if "ResetType" not in body:
            raise RedfishError(400, "ActionParameterMissing", "ResetType is required")
        reset_type = body["ResetType"]
        if reset_type not in RESET_TYPES:
            raise RedfishError(
                400,
                "ActionParameterValueNotInList",
                f"ResetType {reset_type!r} is not one of {', '.join(RESET_TYPES)}",
            )
        system.reset(reset_type)
        return 204, None

    def _patch(self, system: SimulatedSystem, body: dict):
        # Check everything before changing anything, so a bad request has no effect.
        unknown = set(body) - {"Boot"}
        boot = body.get("Boot", {})
        if not isinstance(boot, dict):
            raise RedfishError(400, "PropertyValueTypeError", "Boot must be an object")
        unknown |= {f"Boot/{k}" for k in boot} - {
            "Boot/BootSourceOverrideTarget",
            "Boot/BootSourceOverrideEnabled",
        }
        if unknown:
            names = ", ".join(sorted(unknown))
            raise RedfishError(400, "PropertyUnknown", f"cannot set: {names}")
        target = boot.get("BootSourceOverrideTarget", system.boot_target)
        enabled = boot.get("BootSourceOverrideEnabled", system.boot_enabled)
        for value, allowed in ((target, BOOT_TARGETS), (enabled, BOOT_ENABLED)):
            if value not in allowed:
                raise RedfishError(
                    400, "PropertyValueNotInList", f"{value!r} is not one of {allowed}"
                )
        system.boot_target, system.boot_enabled = target, enabled
        return 200, system.resource()


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise RedfishError(
            400, "MalformedJSON", "request body is not valid JSON"
        ) from None
    if not isinstance(data, dict):
        raise RedfishError(400, "MalformedJSON", "request body must be a JSON object")
    return data


def make_server(bmc: BMC, host="127.0.0.1", port=0, log=False) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "mlo-redfish-sim"

        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            status, payload = bmc.handle(
                self.command, self.path, body, self.headers.get("Authorization")
            )
            data = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="redfish"')
            if data:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("OData-Version", "4.0")
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

        def log_message(self, fmt, *args):
            if log:
                super().log_message(fmt, *args)

    return ThreadingHTTPServer((host, port), Handler)
