import subprocess
from pathlib import Path

import pytest
import yaml
from test_reconciler import machine

from mlo.ansible import (
    PLAYBOOK_DIR,
    AnsibleDriver,
    Recap,
    _ansible_playbook,
    parse_recap,
)
from mlo.cli import main
from mlo.driver import DriverError

WEB = machine("web-01")

RECAP = """
PLAY RECAP *********************************************************************
web-01                     : ok=9    changed={changed}    unreachable={unreachable}    failed={failed}    skipped=0    rescued=0    ignored=0
"""


def fake_run(stdout="", code=0, seen=None):
    def run(cmd, **kwargs):
        if seen is not None:
            seen.append((cmd, kwargs, Path(cmd[cmd.index("-i") + 1]).read_text()))
        return subprocess.CompletedProcess(cmd, code, stdout, "")

    return run


def recap(changed=0, unreachable=0, failed=0):
    return RECAP.format(changed=changed, unreachable=unreachable, failed=failed)


def test_inventory_pins_the_host_key():
    inv = AnsibleDriver(Path("/keys")).inventory(WEB)
    host = inv["web"]["hosts"]["web-01"]
    assert (host["ansible_host"], host["ansible_port"]) == ("127.0.0.1", 2201)
    assert host["ansible_user"] == "mlo"
    assert host["ansible_ssh_private_key_file"] == "/keys/id_ed25519"
    assert "StrictHostKeyChecking=yes" in host["ansible_ssh_common_args"]
    assert "UserKnownHostsFile=/keys/known_hosts" in host["ansible_ssh_common_args"]


def test_run_targets_one_machine_with_our_config():
    seen = []
    driver = AnsibleDriver(Path("/keys"), run=fake_run(recap(changed=4), seen=seen))
    result = driver.run(WEB)
    assert result.recap == Recap(ok=9, changed=4, unreachable=0, failed=0)
    ((cmd, kwargs, inventory),) = seen
    assert cmd[cmd.index("--limit") + 1] == "web-01"
    assert cmd[-1].endswith("site.yml") and "--check" not in cmd
    assert kwargs["env"]["ANSIBLE_CONFIG"].endswith("ansible/ansible.cfg")
    assert "web-01" in yaml.safe_load(inventory)["web"]["hosts"]


def test_check_mode():
    seen = []
    AnsibleDriver(Path("/k"), run=fake_run(recap(), seen=seen)).run(WEB, check=True)
    assert seen[0][0][-2:] == ["--check", "--diff"]


@pytest.mark.parametrize(
    "stdout,code,expected",
    [
        (
            'fatal: [web-01]: FAILED! => {"msg": "No package matching nginxx"}\n'
            + recap(failed=1),
            2,
            "No package matching nginxx",
        ),
        (
            'fatal: [web-01]: UNREACHABLE! => {"msg": "Connection refused"}\n'
            + recap(unreachable=1),
            4,
            "Connection refused",
        ),
        ("ERROR! the playbook could not be found", 1, "could not be found"),
    ],
)
def test_failures_say_what_went_wrong(stdout, code, expected):
    driver = AnsibleDriver(Path("/k"), run=fake_run(stdout, code))
    with pytest.raises(DriverError, match=expected):
        driver.run(WEB)


def test_recap_for_another_host_is_ignored():
    assert parse_recap(recap().replace("web-01", "web-02"), "web-01") is None


def test_configure_also_runs_the_inner_driver():
    driver = AnsibleDriver(Path("/k"), run=fake_run(recap()))
    driver.configure(WEB)
    assert driver.inner.calls == [("web-01", "configure")]


def test_playbook_passes_syntax_check(tmp_path):
    """Real ansible-playbook: catches YAML mistakes and unknown modules."""
    driver = AnsibleDriver(tmp_path)
    for role in ("web", "db"):
        m = machine(f"{role}-01")
        m = m.model_copy(update={"role": role})
        inventory = tmp_path / f"{role}.yml"
        inventory.write_text(yaml.safe_dump(driver.inventory(m)))
        result = subprocess.run(
            [
                _ansible_playbook(),
                "-i",
                str(inventory),
                "--syntax-check",
                str(PLAYBOOK_DIR / "site.yml"),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={
                "ANSIBLE_CONFIG": str(PLAYBOOK_DIR / "ansible.cfg"),
                "PATH": "/usr/bin:/bin",
            },
        )
        assert result.returncode == 0, result.stdout + result.stderr


def test_cli_check_mode_exit_codes(monkeypatch, capsys):
    outputs = iter([recap(changed=0), recap(changed=2)])

    def run(self, machine, check=False):
        from mlo.ansible import RunResult, parse_recap

        out = next(outputs)
        return RunResult(parse_recap(out, machine.name), out)

    monkeypatch.setattr(AnsibleDriver, "run", run)
    assert main(["configure", "web-01", "--check"]) == 0
    assert main(["configure", "web-01", "--check"]) == 3  # it would change things
    assert "web-01: ok=9 changed=2" in capsys.readouterr().out
    assert main(["configure", "nope-01"]) == 1
