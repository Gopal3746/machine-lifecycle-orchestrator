"""Command-line entry point."""

import argparse
import sys
from pathlib import Path

from mlo.inventory import InventoryError, load_inventory


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mlo")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="check the inventory")
    validate.add_argument("--inventory", type=Path, default=Path("inventory/machines"))
    args = parser.parse_args(argv)

    try:
        machines = load_inventory(args.inventory)
    except InventoryError as exc:
        for problem in exc.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1

    for m in machines.values():
        print(f"{m.name}  role={m.role}  desired={m.desired_state}")
    print(f"{len(machines)} machine(s) valid")
    return 0
