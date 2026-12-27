import base64
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from mlo.inventory import load_inventory
from mlo.redfish_sim import BMC, make_server

REPO = Path(__file__).parent.parent
SYSTEM = "/redfish/v1/Systems/db-01"
RESET = f"{SYSTEM}/Actions/ComputerSystem.Reset"
GOOD = "Basic " + base64.b64encode(b"admin:secret").decode()


@pytest.fixture
def bmc():
    machines = load_inventory(REPO / "inventory/machines").values()
    return BMC(machines, "admin", "secret", faults={"web-01"})


@pytest.fixture
def call(bmc):
    server = make_server(bmc)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    base = f"http://127.0.0.1:{server.server_port}"

    def call(method, path, body=None, auth=GOOD):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(base + path, data=data, method=method)
        if auth:
            request.add_header("Authorization", auth)
        if data:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        return status, json.loads(raw) if raw else None

    yield call
    server.shutdown()
    server.server_close()


def message_id(body):
    return body["error"]["code"].rsplit(".", 1)[1]


def test_service_root_needs_no_sign_in(call):
    status, body = call("GET", "/redfish/v1/", auth=None)
    assert status == 200 and body["Systems"] == {"@odata.id": "/redfish/v1/Systems"}


@pytest.mark.parametrize(
    "auth", [None, "Basic " + base64.b64encode(b"admin:wrong").decode(), "Basic !!"]
)
def test_everything_else_does(call, auth):
    status, body = call("GET", "/redfish/v1/Systems", auth=auth)
    assert status == 401 and message_id(body) == "InsufficientPrivilege"


def test_collection_lists_every_inventory_machine(call):
    status, body = call("GET", "/redfish/v1/Systems")
    assert status == 200 and body["Members@odata.count"] == 2
    assert {"@odata.id": SYSTEM} in body["Members"]


def test_system_reports_inventory_hardware(call):
    status, body = call("GET", SYSTEM)
    assert status == 200
    assert body["ProcessorSummary"]["Count"] == 2
    assert body["MemorySummary"]["TotalSystemMemoryGiB"] == 2
    assert body["PowerState"] == "Off"
    assert body["Actions"]["#ComputerSystem.Reset"]["target"] == RESET


def test_power_on_is_idempotent_and_off_works(call, bmc):
    assert call("POST", RESET, {"ResetType": "On"}) == (204, None)
    assert call("POST", RESET, {"ResetType": "On"}) == (204, None)
    assert bmc.systems["db-01"].boots == 1  # second On did nothing
    assert call("POST", RESET, {"ResetType": "ForceOff"}) == (204, None)
    assert call("GET", SYSTEM)[1]["PowerState"] == "Off"


def test_restart_needs_a_running_system(call):
    status, _ = call("POST", RESET, {"ResetType": "ForceRestart"})
    assert status == 409


@pytest.mark.parametrize(
    "body,expected",
    [
        ({}, "ActionParameterMissing"),
        ({"ResetType": "Reboot"}, "ActionParameterValueNotInList"),
    ],
)
def test_bad_reset_is_rejected(call, body, expected):
    status, error = call("POST", RESET, body)
    assert status == 400 and message_id(error) == expected


def test_one_time_boot_override_is_used_up(call, bmc):
    status, body = call(
        "PATCH",
        SYSTEM,
        {
            "Boot": {
                "BootSourceOverrideTarget": "Pxe",
                "BootSourceOverrideEnabled": "Once",
            }
        },
    )
    assert status == 200 and body["Boot"]["BootSourceOverrideTarget"] == "Pxe"
    call("POST", RESET, {"ResetType": "On"})
    assert bmc.systems["db-01"].last_boot_source == "Pxe"
    boot = call("GET", SYSTEM)[1]["Boot"]
    assert boot["BootSourceOverrideEnabled"] == "Disabled"


@pytest.mark.parametrize(
    "body,expected",
    [
        ({"PowerState": "On"}, "PropertyUnknown"),
        ({"Boot": {"BootSourceOverrideTarget": "Floppy"}}, "PropertyValueNotInList"),
        (
            {
                "Boot": {
                    "BootSourceOverrideTarget": "Pxe",
                    "BootSourceOverrideEnabled": "x",
                }
            },
            "PropertyValueNotInList",
        ),
    ],
)
def test_bad_patch_changes_nothing(call, body, expected):
    status, error = call("PATCH", SYSTEM, body)
    assert status == 400 and message_id(error) == expected
    assert call("GET", SYSTEM)[1]["Boot"]["BootSourceOverrideTarget"] == "None"


def test_malformed_json(call):
    status, error = call("PATCH", SYSTEM, ["not", "an", "object"])
    assert status == 400 and message_id(error) == "MalformedJSON"


@pytest.mark.parametrize(
    "method,path,expected",
    [
        ("GET", "/redfish/v1/Systems/nope", 404),
        ("GET", "/redfish/v1/Chassis", 404),
        ("GET", "/elsewhere", 404),
        ("DELETE", SYSTEM, 405),
        ("GET", RESET, 405),
    ],
)
def test_unknown_paths_and_methods(call, method, path, expected):
    assert call(method, path)[0] == expected


def test_injected_fault(call):
    status, body = call(
        "POST",
        "/redfish/v1/Systems/web-01/Actions/ComputerSystem.Reset",
        {"ResetType": "On"},
    )
    assert status == 503 and "simulated" in body["error"]["message"]


def test_fault_for_unknown_system_is_rejected():
    with pytest.raises(ValueError, match="nope"):
        BMC([], "a", "b", faults={"nope"})
