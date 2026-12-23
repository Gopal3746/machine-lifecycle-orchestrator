# GitOps Machine Lifecycle Orchestrator

Declare machines as YAML in Git. The orchestrator's job is to make the real
machines match. Machines are QEMU virtual machines; hardware management is
simulated.

**Status:** inventory validation, the lifecycle state machine, and the state
store. Nothing is provisioned yet.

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
