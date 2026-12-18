from pathlib import Path

import pytest

from mlo.cli import main
from mlo.inventory import InventoryError, load_inventory

REPO = Path(__file__).parent.parent

TEMPLATE = """\
name: {name}
role: web
desired_state: ready
hardware: {{cpus: 2, memory_mb: 1024, disk_gb: 10}}
network: {{mac: {mac}, ssh_port: {port}}}
"""


def write(directory, name="web-01", mac='"52:54:00:00:00:01"', port=2201, file=None):
    path = directory / f"{file or name}.yaml"
    path.write_text(TEMPLATE.format(name=name, mac=mac, port=port))
    return path


def problems(directory):
    with pytest.raises(InventoryError) as exc:
        load_inventory(directory)
    return exc.value.problems


def test_committed_inventory_is_valid():
    assert set(load_inventory(REPO / "inventory/machines")) == {"db-01", "web-01"}


def test_unknown_key_is_rejected(tmp_path):
    path = write(tmp_path)
    path.write_text(path.read_text() + "rolle: db\n")
    assert "rolle" in problems(tmp_path)[0]


def test_duplicate_key_is_rejected(tmp_path):
    path = write(tmp_path)
    path.write_text(path.read_text() + "role: db\n")
    assert "duplicate key 'role'" in problems(tmp_path)[0]


def test_unquoted_numeric_mac_is_rejected(tmp_path):
    # YAML 1.1 reads 52:54:00:12:34:56 as a base-60 integer.
    write(tmp_path, mac="52:54:00:12:34:56")
    assert "network.mac" in problems(tmp_path)[0]


def test_name_must_match_filename(tmp_path):
    write(tmp_path, file="other")
    assert "must match file" in problems(tmp_path)[0]


def test_shared_mac_and_port_are_both_reported(tmp_path):
    write(tmp_path, name="web-01")
    write(tmp_path, name="web-02")
    found = problems(tmp_path)
    assert len(found) == 2
    assert all("web-01, web-02" in p for p in found)


def test_all_bad_files_are_reported(tmp_path):
    write(tmp_path, name="web-01", port=80)
    (tmp_path / "web-02.yaml").write_text("name: [")
    assert len(problems(tmp_path)) == 2


@pytest.mark.parametrize("sub", ["", "missing"])
def test_empty_or_missing_directory_is_an_error(tmp_path, sub):
    assert problems(tmp_path / sub)


def test_cli_exit_codes(tmp_path, capsys):
    write(tmp_path)
    assert main(["validate", "--inventory", str(tmp_path)]) == 0
    write(tmp_path, name="web-02")
    assert main(["validate", "--inventory", str(tmp_path)]) == 1
    assert "ssh_port 2201" in capsys.readouterr().err
