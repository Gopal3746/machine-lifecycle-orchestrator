"""Build the cloud-init seed that sets up a VM on its first boot.

cloud-init runs inside the Ubuntu cloud image and reads a small disk labelled
CIDATA (its "NoCloud" data source). The seed sets the hostname, adds an admin
user that accepts only our SSH key, and installs an SSH host key that we
generated. Because we know the VM's host key in advance, SSH can verify it is
talking to that VM instead of trusting whatever answers on the port.
"""

import io
import os
import secrets
from pathlib import Path

import pycdlib
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mlo.inventory import Machine

USER = "mlo"
CLIENT_KEY = "id_ed25519"
KNOWN_HOSTS = "known_hosts"


def new_keypair(comment: str) -> tuple[str, str]:
    """Return (OpenSSH private key, public key line) for a new ed25519 key."""
    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    public = (
        key.public_key()
        .public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
        .decode()
    )
    return private, f"{public} {comment}"


def _write_private(path: Path, text: str) -> None:
    # Create with 0600 from the start; ssh refuses keys others can read.
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def client_key(ssh_dir: Path) -> Path:
    """The key the orchestrator signs in with, created on first use."""
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = ssh_dir / CLIENT_KEY
    if not path.exists():
        private, public = new_keypair("mlo-orchestrator")
        _write_private(path, private)
        path.with_suffix(".pub").write_text(public + "\n")
    return path


def trust_host(ssh_dir: Path, port: int, public_line: str) -> None:
    """Pin this host key for 127.0.0.1:port, replacing any older one."""
    path = ssh_dir / KNOWN_HOSTS
    host = f"[127.0.0.1]:{port}"
    lines = path.read_text().splitlines() if path.exists() else []
    kept = [line for line in lines if not line.startswith(f"{host} ")]
    key_type, key = public_line.split()[:2]
    path.write_text("\n".join([*kept, f"{host} {key_type} {key}"]) + "\n")


def user_data(
    machine: Machine, client_public: str, host_private: str, host_public: str
):
    config = {
        "hostname": machine.name,
        "users": [
            {
                "name": USER,
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "shell": "/bin/bash",
                "ssh_authorized_keys": [client_public],
            }
        ],
        "ssh_pwauth": False,
        "disable_root": True,
        # Replace the image's host keys with the one we pinned.
        "ssh_deletekeys": True,
        "ssh_genkeytypes": [],
        "ssh_keys": {"ed25519_private": host_private, "ed25519_public": host_public},
    }
    return "#cloud-config\n" + yaml.safe_dump(config, sort_keys=False)


def write_seed(path: Path, machine: Machine, ssh_dir: Path) -> None:
    """Write a CIDATA ISO for this machine and pin its new host key."""
    client_public = client_key(ssh_dir).with_suffix(".pub").read_text().strip()
    host_private, host_public = new_keypair(f"root@{machine.name}")
    files = {
        # A new instance-id tells cloud-init this is a fresh install.
        "meta-data": yaml.safe_dump(
            {
                "instance-id": f"{machine.name}-{secrets.token_hex(4)}",
                "local-hostname": machine.name,
            }
        ),
        "user-data": user_data(machine, client_public, host_private, host_public),
    }
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, rock_ridge="1.09", vol_ident="CIDATA")
    for name, text in files.items():
        data = text.encode()
        iso.add_fp(
            io.BytesIO(data),
            len(data),
            f"/{name.replace('-', '').upper()}.;1",  # ISO 9660's own 8.3 name
            rr_name=name,
            joliet_path=f"/{name}",
        )
    tmp = path.with_suffix(".tmp")
    iso.write(str(tmp))
    iso.close()
    tmp.replace(path)  # the seed holds a private key: never leave it half-written
    os.chmod(path, 0o600)
    trust_host(ssh_dir, machine.network.ssh_port, host_public)
