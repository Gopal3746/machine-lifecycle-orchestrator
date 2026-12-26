import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_reconciler import inventory, machine

from mlo.cli import main
from mlo.driver import DriverError, FakeDriver
from mlo.lifecycle import Phase, Status
from mlo.reconciler import BUILD, RetryPolicy, apply, plan
from mlo.store import Store

REPO = Path(__file__).parent.parent
T0 = datetime(2026, 1, 1, tzinfo=UTC)
NOW_POLICY = RetryPolicy(base=timedelta(0))  # retry as soon as it is due
DEFAULT_POLICY = RetryPolicy()


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "state.db")) as s:
        yield s


def run(store, machines, driver, policy=NOW_POLICY):
    plans = plan(machines, store.all(), failed_since=store.updated_at(), policy=policy)
    return apply(plans, store, driver), plans


def test_delay_doubles_up_to_the_cap():
    policy = RetryPolicy(base=timedelta(seconds=30), cap=timedelta(minutes=2))
    assert [policy.delay(n).total_seconds() for n in range(1, 6)] == [
        30,
        60,
        120,
        120,
        120,
    ]


@pytest.mark.parametrize("bad", [{"max_attempts": 0}, {"base": timedelta(-1)}])
def test_policy_rejects_nonsense(bad):
    with pytest.raises(ValueError):
        RetryPolicy(**bad)


def planned(status, elapsed, policy=DEFAULT_POLICY):
    (p,) = plan(
        inventory(machine()),
        {"web-01": status},
        failed_since={"web-01": T0},
        now=T0 + elapsed,
        policy=policy,
    )
    return p


def test_retry_waits_for_backoff():
    failed = Status(Phase.BURN_IN).fail("disk timeout")
    p = planned(failed, timedelta(seconds=29))
    assert not p.changes
    assert p.note.endswith("attempt 2 of 3 at 00:00:30 UTC")

    p = planned(failed, timedelta(seconds=30))
    assert (p.retry, p.steps) == (2, BUILD[3:])


def test_gives_up_after_max_attempts():
    failed = Status(Phase.BURN_IN, attempts=2).fail("disk timeout")
    p = planned(failed, timedelta(days=1))
    assert not p.changes
    assert "gave up after 3 attempt(s)" in p.note
    assert "mlo retry web-01" in p.note


def test_failed_removal_is_retried_before_rebuilding():
    failed = Status(Phase.DECOMMISSIONING).fail("disk busy")
    p = planned(failed, timedelta(days=1))
    assert (p.retry, p.steps) == (2, (Phase.DECOMMISSIONED, *BUILD))


def test_flaky_step_succeeds_on_retry(store):
    class Flaky(FakeDriver):
        failures = 1

        def burn_in(self, machine):
            super().burn_in(machine)
            if self.failures:
                self.failures -= 1
                raise DriverError("thermal throttling")

    machines, driver = inventory(machine()), Flaky()
    results, _ = run(store, machines, driver)
    assert results["web-01"].attempts == 1

    results, (p,) = run(store, machines, driver)
    assert p.retry == 2
    assert results["web-01"] == Status(Phase.READY)  # count resets on success
    assert [a for _, a in driver.calls].count("burn_in") == 2
    reasons = [e["reason"] for e in store.events("web-01")]
    assert reasons.count("attempt 2") == 1


def test_persistent_failure_stops_at_the_limit(store):
    machines = inventory(machine())
    driver = FakeDriver([("web-01", "burn_in")])
    for _ in range(5):
        results, _ = run(store, machines, driver)
    assert results["web-01"].attempts == 3
    assert [a for _, a in driver.calls].count("burn_in") == 3


def test_cli_gives_up_then_manual_retry_recovers(tmp_path, capsys):
    common = [
        "--inventory",
        str(REPO / "inventory/machines"),
        "--state",
        str(tmp_path / "state.db"),
    ]
    fast = [*common, "--retry-delay", "0"]
    for _ in range(3):
        assert main(["apply", *fast, "--fail", "db-01:burn_in"]) == 1
    capsys.readouterr()

    assert main(["plan", *fast]) == 0
    assert "gave up after 3 attempt(s)" in capsys.readouterr().out

    state = ["--state", str(tmp_path / "state.db")]
    assert main(["retry", "db-01", *state]) == 0
    assert main(["retry", "web-01", *state]) == 1  # web-01 is ready, not failed
    assert main(["apply", *common]) == 0
    out = capsys.readouterr().out
    assert "db-01  burn_in -> configuring" in out
    assert "all machines match the inventory" in out


def test_version_1_database_is_migrated(tmp_path):
    path = tmp_path / "state.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """
            CREATE TABLE machines (name TEXT PRIMARY KEY, phase TEXT NOT NULL,
                failed_during TEXT, reason TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL, machine TEXT NOT NULL, from_phase TEXT,
                to_phase TEXT NOT NULL, reason TEXT);
            INSERT INTO machines VALUES
                ('web-01', 'failed', 'burn_in', 'old failure', '2026-01-01'),
                ('db-01', 'ready', NULL, NULL, '2026-01-01');
            PRAGMA user_version = 1;
            """
        )
    with closing(Store(path)) as store:
        assert store.all() == {
            "db-01": Status(Phase.READY),
            "web-01": Status(Phase.FAILED, Phase.BURN_IN, "old failure", 1),
        }
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
