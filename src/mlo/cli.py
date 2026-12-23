"""Command-line entry point."""

import argparse
import json
import sys
from contextlib import closing
from pathlib import Path

from mlo.inventory import InventoryError, load_inventory
from mlo.store import Store, StoreError


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return args.run(args)
    except InventoryError as exc:
        for problem in exc.problems:
            print(f"error: {problem}", file=sys.stderr)
    except StoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
    return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mlo")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser("validate", help="check the inventory")
    validate.add_argument("--inventory", type=Path, default=Path("inventory/machines"))
    validate.set_defaults(run=_validate)

    status = commands.add_parser("status", help="show where each machine is")
    status.set_defaults(run=_status)

    events = commands.add_parser("events", help="print the audit log as JSON lines")
    events.add_argument("--machine", help="only this machine")
    events.set_defaults(run=_events)

    for command in (status, events):
        command.add_argument("--state", type=Path, default=Path("var/state.db"))
    return parser


def _validate(args: argparse.Namespace) -> int:
    machines = load_inventory(args.inventory)
    for m in machines.values():
        print(f"{m.name}  role={m.role}  desired={m.desired_state}")
    print(f"{len(machines)} machine(s) valid")
    return 0


def _status(args: argparse.Namespace) -> int:
    with closing(_open_existing(args.state)) as store:
        for name, status in store.all().items():
            detail = ""
            if status.failed_during:
                detail = f"  during={status.failed_during}  reason={status.reason}"
            print(f"{name}  {status.phase}{detail}")
    return 0


def _events(args: argparse.Namespace) -> int:
    with closing(_open_existing(args.state)) as store:
        for event in store.events(args.machine):
            print(json.dumps(event))
    return 0


def _open_existing(path: Path) -> Store:
    # Reading must not create an empty database at a mistyped path.
    if not path.is_file():
        raise StoreError(f"{path}: no state recorded yet")
    return Store(path)
