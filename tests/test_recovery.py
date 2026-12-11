"""Crash-recovery tests using the pager's fault-injection hooks."""

import os

import pytest

import picodb
from picodb.errors import SimulatedCrash


def _setup(path):
    db = picodb.connect(path)
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO t VALUES (1, 'committed')")
    return db


def _crash(db):
    """Abandon the process state without any cleanup, as a real crash would."""
    db.pager._f.close()


def test_crash_after_wal_commit_is_recovered(path):
    db = _setup(path)
    db.pager.fault = "after_wal"
    with pytest.raises(SimulatedCrash):
        db.execute("INSERT INTO t VALUES (2, 'in wal only')")
    _crash(db)
    assert os.path.exists(path + "-wal")

    db = picodb.connect(path)  # recovery replays the WAL
    assert db.pager.recovered_frames > 0
    assert not os.path.exists(path + "-wal")
    assert db.query("SELECT id, v FROM t ORDER BY id") == [(1, "committed"), (2, "in wal only")]
    db.close()


def test_torn_wal_is_discarded(path):
    db = _setup(path)
    db.execute("BEGIN")
    for i in range(2, 400):
        db.execute("INSERT INTO t VALUES (?, ?)", (i, "x" * 100))
    db.pager.fault = "torn_wal"
    with pytest.raises(SimulatedCrash):
        db.execute("COMMIT")
    _crash(db)

    db = picodb.connect(path)
    assert db.pager.recovered_frames == 0
    assert db.query("SELECT COUNT(*) FROM t") == [(1,)]
    # the database is fully usable afterwards
    db.execute("INSERT INTO t VALUES (2, 'after recovery')")
    assert db.query("SELECT v FROM t WHERE id = 2") == [("after recovery",)]
    db.close()


def test_crash_during_schema_change_keeps_old_schema(path):
    db = _setup(path)
    db.pager.fault = "torn_wal"
    with pytest.raises(SimulatedCrash):
        db.execute("CREATE TABLE other (x INTEGER)")
    _crash(db)
    db = picodb.connect(path)
    assert db.tables() == ["t"]
    db.close()


def test_garbage_wal_is_ignored(path):
    db = _setup(path)
    db.close()
    with open(path + "-wal", "wb") as f:
        f.write(b"not a wal at all")
    db = picodb.connect(path)
    assert db.query("SELECT COUNT(*) FROM t") == [(1,)]
    db.close()


def test_data_persists_across_reopen(path):
    db = _setup(path)
    db.execute("CREATE INDEX iv ON t (v)")
    db.execute("BEGIN")
    for i in range(2, 3000):
        db.execute("INSERT INTO t VALUES (?, ?)", (i, f"value-{i % 97}"))
    db.execute("COMMIT")
    db.close()

    db = picodb.connect(path)
    assert db.query("SELECT COUNT(*) FROM t") == [(2999,)]
    assert db.query("SELECT COUNT(*) FROM t WHERE v = 'value-5'") == [(31,)]
    plan = "\n".join(r[0] for r in db.query("EXPLAIN SELECT * FROM t WHERE v = 'value-5'"))
    assert "IndexScan" in plan
    db.close()
