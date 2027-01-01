# GitOps Machine Lifecycle Orchestrator

Declare machines as YAML in Git. The orchestrator's job is to make the real
machines match. Machines are QEMU virtual machines; hardware management is
simulated.

**Status:** the reconciler provisions real QEMU VMs through a simulated
Redfish BMC and configures them with Ansible. Burn-in is still simulated.

## Usage

    python3 -m venv .venv && source .venv/bin/activate
    pip install -e ".[dev]"
    mlo validate
    pytest

Each machine is one file, `inventory/machines/<name>.yaml`.

## Lifecycle

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> provisioning
    provisioning --> burn_in
    burn_in --> configuring
    configuring --> validating
    validating --> ready
    ready --> configuring: config drift
    ready --> validating: health re-check
    decommissioning --> decommissioned
    decommissioned --> pending: declared again
```

Not drawn: any working phase can fail, and a retry resumes that same phase.
Every other phase except `decommissioned` can move to `decommissioning`.

## State and audit log

`var/state.db` (SQLite, not committed) holds each machine's current phase and an
event for every change. The two are written in one transaction, and database
triggers reject edits to past events.

    mlo status
    mlo events --machine web-01    # JSON lines

## Plan and apply

    mlo plan                          # what would change; never writes
    mlo apply                         # make it so
    mlo apply --fail web-01:burn_in   # fake driver: make one step fail

Each transition is saved before the next starts. If `apply` crashes, the next
run resumes the interrupted step, so every driver step must be safe to repeat.
A failed step is retried on later runs with exponential backoff (30 s, then
60 s), up to 3 attempts per phase. After that the machine waits for a person:
fix the cause, then run `mlo retry <name>` for a fresh set of attempts. Machines removed from
the inventory are left alone; set `desired_state: absent` to remove one.

## Simulated Redfish BMC

Redfish is the standard REST API for a server's management controller
(BMC). `mlo bmc-sim` serves one simulated system per inventory machine on
127.0.0.1, with power actions and a boot override:

    MLO_BMC_PASSWORD=secret mlo bmc-sim --port 8000
    curl -u admin:secret 127.0.0.1:8000/redfish/v1/Systems/web-01
    curl -u admin:secret -X POST -H 'Content-Type: application/json' \
      -d '{"ResetType": "On"}' \
      127.0.0.1:8000/redfish/v1/Systems/web-01/Actions/ComputerSystem.Reset

State is in memory and resets when the simulator stops.

With the simulator running, `apply` can provision through it:

    MLO_BMC_PASSWORD=secret mlo apply --driver redfish --bmc-url http://127.0.0.1:8000

The Redfish driver checks each system's CPUs and memory against the inventory,
sets a one-time network (PXE) boot, powers it on and waits until the BMC
reports it on; removal powers it off. Burn-in and configuration are still
simulated.

## Real VMs with QEMU

With `--qemu`, each simulated BMC controls a real QEMU VM, so a power-on
boots one and a power-off stops it. A one-time network (PXE) boot means
"reinstall": the VM gets a fresh copy-on-write disk on the cloud image and a
new cloud-init seed. Needs `brew install qemu` and an Ubuntu cloud image for
your CPU (arm64 on Apple Silicon).

    # terminal 1
    export MLO_BMC_PASSWORD=secret
    export MLO_QEMU_IMAGE=$HOME/vm-images/noble-server-cloudimg-arm64.img
    mlo bmc-sim --qemu

    # terminal 2
    export MLO_BMC_PASSWORD=secret
    mlo apply --driver redfish --ssh

`--ssh` makes provisioning wait until each VM's OS is up and cloud-init has
finished, configures it with Ansible, and makes validation sign in over SSH. Each VM is reachable only from
this computer, on its inventory `ssh_port`:

    ssh -i var/ssh/id_ed25519 -o UserKnownHostsFile=var/ssh/known_hosts \
        -p 2201 mlo@127.0.0.1

The VM's SSH host key is generated before it boots and pinned in
`var/ssh/known_hosts`, so SSH can tell it is talking to the right VM.
Stopping the simulator stops its VMs unless you pass `--keep-vms`.

To check QEMU works on your machine on its own:

    MLO_QEMU_IMAGE=$HOME/vm-images/noble-server-cloudimg-arm64.img \
        python -m pytest tests/test_qemu_real.py -v

## Configuration with Ansible

`ansible/site.yml` gives every machine the `base` role (time sync, SSH
hardening, a kernel setting, and `/etc/mlo/node.json` recording its name and
role), plus the role named in its inventory file: `web` (nginx) or `db`
(PostgreSQL). The orchestrator runs it one machine at a time during the
`configuring` phase. Every task is idempotent: a second run reports
`changed=0`.

    mlo configure web-01            # run the playbook against one VM
    mlo configure web-01 --check    # what would change; exit 3 if anything

## Drift detection

A `ready` machine is not assumed to stay that way. Before planning, `plan`
and `apply` inspect each one through its driver:

| Finding | Detected by | Repair |
|---|---|---|
| powered off (a crash, or stopped by hand) | Redfish `PowerState` | `configuring`: boot from its own disk, wait for the OS, re-run Ansible |
| configuration changed | Ansible check mode reports `changed > 0` | `configuring`: re-run Ansible |
| hardware differs from the inventory | Redfish CPU and memory | `validating`: fails, because software cannot fix it |
| BMC or SSH unreachable | the request fails | `validating`: fails until it can be reached again |

Repairs never repeat burn-in, never reinstall a machine, and record the
reason on the audit event that leaves `ready`. Failed repairs go through the
usual retries. A failed validation is retried from `configuring`, since
checking again cannot fix what it found but re-applying can (for example,
powering a machine back on after a BMC outage). The two phases share one
attempt budget, so that loop still stops at the retry limit.

    mlo plan --driver redfish --ssh                      # shows drift and repairs
    mlo plan --driver redfish --ssh --detailed-exitcode  # exit 2 if anything to do
    mlo plan --drift web-01:config                       # fake driver: pretend
