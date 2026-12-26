import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest

from mlo.cli import main
from mlo.lifecycle import Phase, Status
from mlo.store import StaleState, Store, StoreError

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "var" / "state.db"


@pytest.fixture
def store(path):
    with closing(Store(path, now=lambda: NOW)) as s:
        yield s


def move(store, name, new):
    store.save(name, store.get(name), new)


def test_unknown_machine_is_none(store):
    assert store.get("web-01") is None


def test_status_survives_reopening(store, path):
    failed = store.create("web-01").advance(Phase.PROVISIONING).fail("no disk")
    move(store, "web-01", failed)
    with closing(Store(path)) as reopened:
        assert reopened.all() == {"web-01": failed}


def test_each_change_appends_one_event(store):
    provisioning = store.create("web-01").advance(Phase.PROVISIONING)
    move(store, "web-01", provisioning)
    move(store, "web-01", provisioning.fail("no disk"))
    store.create("db-01")

    events = store.events("web-01")
    assert [(e["from_phase"], e["to_phase"], e["reason"]) for e in events] == [
        (None, "pending", None),
        ("pending", "provisioning", None),
        ("provisioning", "failed", "no disk"),
    ]
    assert events[0]["at"] == "2026-01-02T03:04:05+00:00"
    assert len(store.events()) == 4


def test_second_writer_with_old_status_is_rejected(store, path):
    pending = store.create("web-01")
    with closing(Store(path)) as other:
        other.save("web-01", pending, pending.advance(Phase.PROVISIONING))
    with pytest.raises(StaleState):
        store.save("web-01", pending, pending.advance(Phase.DECOMMISSIONING))
    assert store.get("web-01").phase is Phase.PROVISIONING
    assert len(store.events()) == 2


def test_create_twice_is_rejected(store):
    store.create("web-01")
    with pytest.raises(StaleState):
        store.create("web-01")
    assert len(store.events()) == 1


def test_state_rolls_back_if_the_event_cannot_be_written(store, path):
    pending = store.create("web-01")
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TABLE events")
    with pytest.raises(sqlite3.OperationalError):
        store.save("web-01", pending, pending.advance(Phase.PROVISIONING))
    assert store.get("web-01") == pending


@pytest.mark.parametrize(
    "sql", ["DELETE FROM events", "UPDATE events SET machine = 'x'"]
)
def test_events_are_append_only(store, path, sql):
    store.create("web-01")
    with (
        closing(sqlite3.connect(path)) as db,
        pytest.raises(sqlite3.IntegrityError, match="append-only"),
    ):
        db.execute(sql)


def test_other_schema_version_is_refused(store, path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version = 99")
    with pytest.raises(StoreError, match="version 99 is newer"):
        Store(path)


def test_cli_status_and_events(store, path, capsys):
    move(store, "web-01", store.create("web-01").advance(Phase.PROVISIONING))
    move(store, "web-01", Status(Phase.PROVISIONING).fail("no disk"))
    store.create("db-01")

    assert main(["status", "--state", str(path)]) == 0
    out = capsys.readouterr().out
    assert "db-01  pending\n" in out
    assert "web-01  failed  during=provisioning  attempts=1  reason=no disk\n" in out

    assert main(["events", "--state", str(path), "--machine", "db-01"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    assert json.loads(line)["to_phase"] == "pending"


def test_cli_does_not_create_a_database(tmp_path, capsys):
    path = tmp_path / "typo.db"
    assert main(["status", "--state", str(path)]) == 1
    assert "no state recorded yet" in capsys.readouterr().err
    assert not path.exists()
