# GitOps Machine Lifecycle Orchestrator

Declare machines as YAML in Git. The orchestrator's job is to make the real
machines match. Machines are QEMU virtual machines; hardware management is
simulated.

**Status:** inventory schema and validation. Nothing is provisioned yet.

## Usage

    python3 -m venv .venv && source .venv/bin/activate
    pip install -e ".[dev]"
    mlo validate
    pytest

Each machine is one file, `inventory/machines/<name>.yaml`.
