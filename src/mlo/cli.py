"""Command-line entry point."""

import argparse
import json
import os
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from mlo.ansible import AnsibleDriver
from mlo.driver import DriverError, FakeDriver
from mlo.guest import GuestDriver
from mlo.inventory import InventoryError, load_inventory
from mlo.lifecycle import Phase, Status
from mlo.qemu import QemuBackend, QemuConfig, QemuError
from mlo.reconciler import MachinePlan, RetryPolicy, apply, inspect, plan
from mlo.redfish import RedfishClient, RedfishDriver
from mlo.redfish_sim import BMC, make_server
from mlo.store import Store, StoreError

DEFAULTS = RetryPolicy()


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


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _seconds(text: str) -> float:
    value = float(text)
    if value < 0:
        raise argparse.ArgumentTypeError("cannot be negative")
    return value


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

    plan_cmd = commands.add_parser(
        "plan", help="inspect ready machines and show what apply would change"
    )
    plan_cmd.add_argument(
        "--detailed-exitcode",
        action="store_true",
        help="exit 2 if anything would change (for CI)",
    )
    plan_cmd.set_defaults(run=_plan)

    apply_cmd = commands.add_parser("apply", help="make machines match the inventory")
    apply_cmd.add_argument(
        "--fail",
        action="append",
        default=[],
        metavar="MACHINE:ACTION",
        help="fake driver only: make this step fail (repeatable)",
    )
    apply_cmd.set_defaults(run=_apply)

    configure = commands.add_parser(
        "configure", help="run the Ansible playbook against one machine"
    )
    configure.add_argument("name")
    configure.add_argument(
        "--check",
        action="store_true",
        help="report what would change without changing it (exit 3 if anything)",
    )
    configure.add_argument("--inventory", type=Path, default=Path("inventory/machines"))
    configure.add_argument("--var", type=Path, default=Path("var"))
    configure.set_defaults(run=_configure)

    retry = commands.add_parser(
        "retry", help="give a failed machine a fresh set of attempts"
    )
    retry.add_argument("name")
    retry.set_defaults(run=_retry)

    bmc = commands.add_parser(
        "bmc-sim",
        help="serve a simulated Redfish BMC for every machine in the inventory",
        description="Credentials come from MLO_BMC_USER and MLO_BMC_PASSWORD"
        " (default admin/admin, for local use only).",
    )
    bmc.add_argument("--inventory", type=Path, default=Path("inventory/machines"))
    bmc.add_argument("--port", type=int, default=8000)
    bmc.add_argument(
        "--fault",
        action="append",
        default=[],
        metavar="MACHINE",
        help="make this system's power actions fail with 503 (repeatable)",
    )
    bmc.add_argument(
        "--qemu",
        action="store_true",
        help="back each system with a real QEMU VM instead of a pretend one",
    )
    bmc.add_argument(
        "--image",
        type=Path,
        default=os.environ.get("MLO_QEMU_IMAGE"),
        help="--qemu: Ubuntu cloud image to install (default: $MLO_QEMU_IMAGE)",
    )
    bmc.add_argument(
        "--keep-vms",
        action="store_true",
        help="--qemu: leave VMs running when the simulator stops",
    )
    bmc.add_argument("--var", type=Path, default=Path("var"), help="VM and key files")
    bmc.set_defaults(run=_bmc_sim)

    for command in (plan_cmd, apply_cmd):
        command.add_argument(
            "--driver",
            choices=["fake", "redfish"],
            default="fake",
            help="machine backend",
        )
        command.add_argument(
            "--bmc-url",
            default="http://127.0.0.1:8000",
            help="redfish driver: BMC address (credentials from MLO_BMC_USER and"
            " MLO_BMC_PASSWORD)",
        )
        command.add_argument(
            "--ssh",
            action="store_true",
            help="redfish driver: wait for each OS to boot, configure it with"
            " Ansible and check it over SSH (needs bmc-sim --qemu)",
        )
        command.add_argument(
            "--var", type=Path, default=Path("var"), help="where the SSH keys are"
        )
        command.add_argument(
            "--drift",
            action="append",
            default=[],
            metavar="MACHINE:KIND",
            help="fake driver only: report this drift (power, config, hardware)",
        )
        command.add_argument(
            "--inventory", type=Path, default=Path("inventory/machines")
        )
        command.add_argument(
            "--max-attempts",
            type=_positive_int,
            default=DEFAULTS.max_attempts,
            help="tries per phase before giving up",
        )
        command.add_argument(
            "--retry-delay",
            type=_seconds,
            default=DEFAULTS.base.total_seconds(),
            metavar="SECONDS",
            help="wait before the first retry; doubles after each failure",
        )
    for command in (status, events, plan_cmd, apply_cmd, retry):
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
                detail = (
                    f"  during={status.failed_during}  attempts={status.attempts}"
                    f"  reason={status.reason}"
                )
            print(f"{name}  {status.phase}{detail}")
    return 0


def _events(args: argparse.Namespace) -> int:
    with closing(_open_existing(args.state)) as store:
        for event in store.events(args.machine):
            print(json.dumps(event))
    return 0


def _plan(args: argparse.Namespace) -> int:
    driver = _driver(args)
    if driver is None:
        return 2
    machines = load_inventory(args.inventory)
    statuses, since = {}, {}
    if args.state.is_file():  # no state yet means every machine is new
        with closing(Store(args.state)) as store:
            statuses, since = store.all(), store.updated_at()
    plans = plan(
        machines,
        statuses,
        failed_since=since,
        policy=_policy(args),
        findings=inspect(machines, statuses, driver),
    )
    for p in plans:
        print(_describe(p))
    changes = sum(p.changes for p in plans)
    print(f"{changes} machine(s) to change")
    # A failed machine waiting for a retry is not a change, but it is not in
    # the state the inventory asks for either.
    failed = sum(1 for p in plans if p.current and p.current.phase is Phase.FAILED)
    if failed:
        print(f"{failed} machine(s) failed")
    return 2 if args.detailed_exitcode and (changes or failed) else 0


def _apply(args: argparse.Namespace) -> int:
    driver = _driver(args)
    if driver is None:
        return 2
    machines = load_inventory(args.inventory)
    with closing(Store(args.state)) as store:
        statuses = store.all()
        plans = plan(
            machines,
            statuses,
            failed_since=store.updated_at(),
            policy=_policy(args),
            findings=inspect(machines, statuses, driver),
        )
        for p in plans:
            if p.note:
                print(f"{p.name}  {p.note}")
        results = apply(plans, store, driver, report=_print_change)

    failed = sorted(n for n, s in results.items() if s and s.phase is Phase.FAILED)
    if failed:
        print(f"failed: {', '.join(failed)}")
        return 1
    print("all machines match the inventory")
    return 0


def _pairs(flag: str, items: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for item in items:
        name, sep, value = item.partition(":")
        if not sep:
            raise ValueError(f"{flag} {item}: expected MACHINE:{flag[2:].upper()}")
        pairs.append((name, value))
    return pairs


def _driver(args: argparse.Namespace):
    """Build the driver the flags ask for, or print why not and return None."""
    fail = getattr(args, "fail", [])
    try:
        if args.ssh and args.driver != "redfish":
            raise ValueError("--ssh works only with --driver redfish")
        for flag, items in (("--fail", fail), ("--drift", args.drift)):
            if items and args.driver != "fake":
                raise ValueError(f"{flag} works only with --driver fake")
        if args.driver == "fake":
            fail_pairs, drift_pairs = (
                _pairs("--fail", fail),
                _pairs("--drift", args.drift),
            )
            try:
                return FakeDriver(fail_pairs, drift_pairs)
            except ValueError as exc:
                flag = "--fail" if "action" in str(exc) else "--drift"
                raise ValueError(f"{flag}: {exc}") from None
        client = RedfishClient(
            args.bmc_url,
            os.environ.get("MLO_BMC_USER", "admin"),
            os.environ.get("MLO_BMC_PASSWORD", "admin"),
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return None
    guest = None
    if args.ssh:
        ssh_dir = args.var.resolve() / "ssh"
        guest = GuestDriver(ssh_dir, inner=AnsibleDriver(ssh_dir))
    return RedfishDriver(client, os=guest)


def _configure(args: argparse.Namespace) -> int:
    machines = load_inventory(args.inventory)
    if args.name not in machines:
        print(f"error: {args.name} is not in the inventory", file=sys.stderr)
        return 1
    driver = AnsibleDriver(args.var.resolve() / "ssh")
    try:
        result = driver.run(machines[args.name], check=args.check)
    except DriverError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(result.output.rstrip())
    r = result.recap
    print(f"{args.name}: ok={r.ok} changed={r.changed}")
    return 3 if args.check and r.changed else 0


def _retry(args: argparse.Namespace) -> int:
    with closing(_open_existing(args.state)) as store:
        status = store.get(args.name)
        if status is None or status.phase is not Phase.FAILED:
            phase = status.phase if status else "unknown"
            print(f"error: {args.name} is {phase}, not failed", file=sys.stderr)
            return 1
        store.save(args.name, status, status.retry(reset=True), note="manual retry")
    print(f"{args.name} will resume {status.retry().phase} on the next apply")
    return 0


def _bmc_sim(args: argparse.Namespace) -> int:
    machines = load_inventory(args.inventory)
    backend = None
    if args.qemu:
        if args.image is None:
            print("error: --qemu needs --image or MLO_QEMU_IMAGE", file=sys.stderr)
            return 2
        try:
            backend = QemuBackend(args.var, QemuConfig.for_host(args.image))
        except QemuError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    try:
        bmc = BMC(
            machines.values(),
            username=os.environ.get("MLO_BMC_USER", "admin"),
            password=os.environ.get("MLO_BMC_PASSWORD", "admin"),
            faults=args.fault,
            backend=backend,
        )
    except ValueError as exc:
        print(f"error: --fault: {exc}", file=sys.stderr)
        return 2
    # Loopback only: this has no TLS and default credentials.
    server = make_server(bmc, "127.0.0.1", args.port, log=True)
    print(f"Redfish simulator on http://127.0.0.1:{server.server_port}/redfish/v1")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if backend is not None and not args.keep_vms:
            for system in bmc.systems.values():
                if system.power == "On":
                    print(f"stopping {system.machine.name}")
                    backend.stop(system.machine, graceful=False)
    return 0


def _open_existing(path: Path) -> Store:
    # Reading must not create an empty database at a mistyped path.
    if not path.is_file():
        raise StoreError(f"{path}: no state recorded yet")
    return Store(path)


def _policy(args: argparse.Namespace) -> RetryPolicy:
    return RetryPolicy(
        max_attempts=args.max_attempts, base=timedelta(seconds=args.retry_delay)
    )


def _describe(p: MachinePlan) -> str:
    current = p.current.phase if p.current else "new"
    if p.note:
        return f"{p.name}  {current}  {p.note}"
    if not p.changes:
        return f"{p.name}  {current}  up to date"
    if p.retry is not None:
        start = [str(current), f"{p.current.retry().phase} (attempt {p.retry})"]
    else:
        start = [f"{current} (resume)" if p.resume else str(current)]
    line = f"{p.name}  {' -> '.join([*start, *p.steps])}"
    return line + (f"  [drift: {'; '.join(p.drift)}]" if p.drift else "")


def _print_change(name: str, old: Status | None, new: Status, note: str | None):
    detail = f"  ({note})" if note else ""
    print(f"{name}  {old.phase if old else 'new'} -> {new.phase}{detail}")
