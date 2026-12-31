import io

import pycdlib
import yaml
from test_reconciler import machine

from mlo import cloudinit


def read_iso(path):
    iso = pycdlib.PyCdlib()
    iso.open(str(path))
    files = {}
    for name in ("user-data", "meta-data"):
        out = io.BytesIO()
        iso.get_file_from_iso_fp(out, joliet_path=f"/{name}")
        files[name] = out.getvalue().decode()
    label = iso.pvd.volume_identifier.decode().strip()
    iso.close()
    return label, files


def test_seed_iso(tmp_path):
    ssh_dir = tmp_path / "ssh"
    cloudinit.write_seed(tmp_path / "seed.iso", machine("web-01"), ssh_dir)
    label, files = read_iso(tmp_path / "seed.iso")
    assert label == "CIDATA"

    assert files["user-data"].startswith("#cloud-config\n")
    config = yaml.safe_load(files["user-data"])
    assert config["hostname"] == "web-01"
    assert config["ssh_pwauth"] is False
    (user,) = config["users"]
    client_pub = (ssh_dir / "id_ed25519.pub").read_text().strip()
    assert user["name"] == "mlo" and user["ssh_authorized_keys"] == [client_pub]

    meta = yaml.safe_load(files["meta-data"])
    assert meta["local-hostname"] == "web-01"
    assert meta["instance-id"].startswith("web-01-")


def test_host_key_is_pinned(tmp_path):
    ssh_dir = tmp_path / "ssh"
    cloudinit.write_seed(tmp_path / "seed.iso", machine("web-01"), ssh_dir)
    _, files = read_iso(tmp_path / "seed.iso")
    host_public = yaml.safe_load(files["user-data"])["ssh_keys"]["ed25519_public"]
    (line,) = (ssh_dir / "known_hosts").read_text().splitlines()
    assert line == "[127.0.0.1]:2201 " + " ".join(host_public.split()[:2])


def test_reinstall_replaces_only_that_hosts_key(tmp_path):
    ssh_dir = tmp_path / "ssh"
    cloudinit.write_seed(tmp_path / "a.iso", machine("web-01"), ssh_dir)
    cloudinit.write_seed(tmp_path / "b.iso", machine("web-02", port=2202), ssh_dir)
    first = (ssh_dir / "known_hosts").read_text()
    cloudinit.write_seed(tmp_path / "c.iso", machine("web-01"), ssh_dir)
    lines = (ssh_dir / "known_hosts").read_text().splitlines()
    assert len(lines) == 2
    assert [x for x in lines if x.startswith("[127.0.0.1]:2201")] != [
        x for x in first.splitlines() if x.startswith("[127.0.0.1]:2201")
    ]


def test_client_key_is_reused_and_private(tmp_path):
    ssh_dir = tmp_path / "ssh"
    key = cloudinit.client_key(ssh_dir)
    text = key.read_text()
    assert cloudinit.client_key(ssh_dir).read_text() == text
    assert text.startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert key.stat().st_mode & 0o777 == 0o600
    assert ssh_dir.stat().st_mode & 0o777 == 0o700
