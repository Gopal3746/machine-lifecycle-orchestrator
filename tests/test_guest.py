import subprocess
from pathlib import Path

import pytest
from test_reconciler import machine

from mlo.driver import DriverError, FakeDriver
from mlo.guest import GuestDriver

WEB = machine("web-01")


def scripted(*outcomes):
    """A fake subprocess.run returning these (returncode, stderr) in order."""
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        code, err = outcome
        return subprocess.CompletedProcess(cmd, code, "", err)

    return run, calls


def driver(run, timeout=60.0):
    now = [0.0]
    return GuestDriver(
        Path("/keys"),
        inner=FakeDriver(),
        boot_timeout=timeout,
        run=run,
        clock=lambda: now[0],
        sleep=lambda s: now.__setitem__(0, now[0] + s),
    )


def test_waits_until_ssh_answers_then_cloud_init_is_done():
    run, calls = scripted((255, "Connection refused"), (255, "reset"), (0, ""))
    g = driver(run)
    g.provision(WEB)
    assert len(calls) == 3
    assert g.inner.calls == [("web-01", "provision")]


def test_cloud_init_warnings_still_count_as_done():
    run, _ = scripted((2, "recoverable errors"))
    driver(run).provision(WEB)


def test_cloud_init_failure():
    run, _ = scripted((1, "status: error"))
    with pytest.raises(DriverError, match="cloud-init failed: status: error"):
        driver(run).provision(WEB)


def test_gives_up_and_says_why():
    run, _ = scripted((255, "Host key verification failed."))
    with pytest.raises(DriverError, match="no SSH after 10s: Host key verification"):
        driver(run, timeout=10).provision(WEB)


def test_ssh_options_pin_the_host_key():
    cmd = driver(None).ssh_command(WEB, "true")
    assert cmd[-2:] == ["mlo@127.0.0.1", "true"]
    assert ["-p", "2201"] == cmd[cmd.index("-p") : cmd.index("-p") + 2]
    assert "StrictHostKeyChecking=yes" in cmd
    assert "UserKnownHostsFile=/keys/known_hosts" in cmd
    assert "BatchMode=yes" in cmd  # never stop to ask for a password


def test_validate_needs_ssh():
    run, _ = scripted((255, "Connection refused"))
    with pytest.raises(DriverError, match="cannot sign in over SSH"):
        driver(run).validate(WEB)
