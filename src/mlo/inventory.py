"""Load and validate the desired state of every machine."""

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

Name = Annotated[str, Field(pattern=r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")]
# 52:54:00 is the prefix QEMU uses for its virtual network cards.
Mac = Annotated[str, Field(pattern=r"^52:54:00(:[0-9a-f]{2}){3}$")]


class InventoryError(Exception):
    """Carries every problem found, so one run reports them all."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("\n".join(problems))


class DesiredState(StrEnum):
    READY = "ready"
    ABSENT = "absent"


class Spec(BaseModel):
    # Reject unknown keys: a typo should fail review, not be ignored.
    model_config = ConfigDict(extra="forbid", frozen=True)


class Hardware(Spec):
    cpus: int = Field(ge=1, le=16)
    memory_mb: int = Field(ge=512, le=65536)
    disk_gb: int = Field(ge=5, le=500)


class Network(Spec):
    mac: Mac
    ssh_port: int = Field(ge=1024, le=65535)


class Machine(Spec):
    name: Name
    role: Name
    desired_state: DesiredState
    hardware: Hardware
    network: Network


class _Loader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate keys; PyYAML keeps the last one."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode):
                continue  # PyYAML itself rejects list and mapping keys.
            key = key_node.value
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key '{key}'", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep)


def load_inventory(directory: Path) -> dict[str, Machine]:
    """Return machines by name, or raise InventoryError listing every problem."""
    if not directory.is_dir():
        raise InventoryError([f"{directory}: not a directory"])

    files = sorted([*directory.glob("*.yaml"), *directory.glob("*.yml")])
    # An empty inventory is more likely a wrong path than a real request.
    if not files:
        raise InventoryError([f"{directory}: no machine files found"])

    machines: list[Machine] = []
    problems: list[str] = []
    for path in files:
        try:
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)
            machine = Machine.model_validate(data)
        except (yaml.YAMLError, UnicodeDecodeError) as exc:
            problems.append(f"{path.name}: invalid YAML: {exc}")
        except ValidationError as exc:
            for err in exc.errors():
                field = ".".join(str(part) for part in err["loc"]) or "file"
                problems.append(f"{path.name}: {field}: {err['msg']}")
        else:
            if machine.name != path.stem:
                problems.append(f"{path.name}: name '{machine.name}' must match file")
            machines.append(machine)

    problems += _duplicates(machines, "name", lambda m: m.name)
    problems += _duplicates(machines, "mac", lambda m: m.network.mac)
    problems += _duplicates(machines, "ssh_port", lambda m: m.network.ssh_port)
    if problems:
        raise InventoryError(problems)
    return {m.name: m for m in machines}


def _duplicates(
    machines: list[Machine], label: str, key: Callable[[Machine], object]
) -> list[str]:
    owners: dict[object, list[str]] = {}
    for machine in machines:
        owners.setdefault(key(machine), []).append(machine.name)
    return [
        f"{label} {value} is used by: {', '.join(names)}"
        for value, names in owners.items()
        if len(names) > 1
    ]
