"""Cost-based join selection: table sizes, row estimates and the index-vs-hash choice."""

import random
import re

import pytest

import picodb


@pytest.fixture
def big(path):
    """3,000 users and 3,000 orders, each order pointing at a random user."""
    rng = random.Random(5)
    db = picodb.connect(path)
    db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, age INTEGER)")
    db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, total REAL)")
    db.execute("BEGIN")
    for i in range(1, 3001):
        db.execute("INSERT INTO users VALUES (?, ?)", (i, rng.randint(18, 90)))
        db.execute("INSERT INTO orders VALUES (?, ?, ?)", (i, rng.randint(1, 3000), rng.uniform(1, 500)))
    db.execute("COMMIT")
    yield db
    db.close()


def _join_line(db, sql):
    return next(r[0].strip() for r in db.query("EXPLAIN " + sql) if "Join" in r[0])


def test_row_counts_track_inserts_deletes_and_rollback(db):
    db.execute("CREATE TABLE t (x INTEGER)")
    db.execute("BEGIN")
    for i in range(100):
        db.execute("INSERT INTO t VALUES (?)", (i,))
    db.execute("COMMIT")
    assert db.catalog.row_count("t") == 100
    db.execute("DELETE FROM t WHERE x < 10")
    assert db.catalog.row_count("t") == 90
    db.execute("BEGIN; DELETE FROM t; ROLLBACK")
    assert db.catalog.row_count("t") == 90


def test_range_estimate_interpolates_between_min_and_max(big):
    plan = "\n".join(r[0] for r in big.query("EXPLAIN SELECT * FROM orders o JOIN users u "
                                             "ON u.id = o.user_id WHERE o.id <= 300"))
    estimate = int(re.search(r"est\. ([\d,]+) outer rows", plan).group(1).replace(",", ""))
    assert 290 <= estimate <= 310  # true answer: 300 of 3,000 ids


def test_full_join_picks_hash_join(big):
    line = _join_line(big, "SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id")
    assert line.startswith("-> HashJoin users AS u")
    assert "hash cost" in line and "beats index" in line


def test_selective_join_picks_index_join(big):
    for where in ("WHERE o.id = 7", "WHERE o.id <= 100"):
        line = _join_line(big, f"SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id {where}")
        assert line.startswith("-> IndexNestedLoopJoin users AS u USING __pk_users_id"), line


def test_both_strategies_return_the_same_rows(big):
    full = big.query("SELECT o.id, u.age FROM orders o JOIN users u ON u.id = o.user_id ORDER BY o.id")
    some = big.query("SELECT o.id, u.age FROM orders o JOIN users u ON u.id = o.user_id "
                     "WHERE o.id <= 100 ORDER BY o.id")
    assert "HashJoin" in _join_line(big, "SELECT * FROM orders o JOIN users u ON u.id = o.user_id")
    assert "IndexNestedLoopJoin" in _join_line(big, "SELECT * FROM orders o JOIN users u "
                                                    "ON u.id = o.user_id WHERE o.id <= 100")
    assert len(full) == 3000 and full[:100] == some


def test_small_tables_prefer_the_index(db):
    db.execute("""CREATE TABLE a (id INTEGER PRIMARY KEY, b_id INTEGER);
                  CREATE TABLE b (id INTEGER PRIMARY KEY);
                  INSERT INTO a VALUES (1, 1), (2, 2); INSERT INTO b VALUES (1), (2), (3)""")
    assert "IndexNestedLoopJoin" in _join_line(db, "SELECT * FROM a JOIN b ON b.id = a.b_id")
