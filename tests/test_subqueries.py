"""Subqueries: IN (SELECT ...), scalar subqueries and EXISTS.

Unit tests plus differential tests against SQLite.
"""

import random
import sqlite3

import pytest

import picodb
from picodb import SchemaError
from test_differential import JOIN_SCHEMA, SCHEMA, WORDS, _assert_same, _rand_predicate, _rand_row


@pytest.fixture
def shop(db):
    db.execute("""
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, city TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL);
        INSERT INTO customers VALUES (1, 'Asha', 'Bengaluru'), (2, 'Rahul', 'Pune'), (3, 'Meera', 'Bengaluru');
        INSERT INTO orders VALUES (1, 1, 10.0), (2, 1, 20.0), (3, 2, 5.0), (4, 99, 1.0);
    """)
    return db


def test_in_subquery(shop):
    rows = shop.query("SELECT name FROM customers WHERE id IN (SELECT customer_id FROM orders) ORDER BY name")
    assert rows == [("Asha",), ("Rahul",)]
    rows = shop.query("SELECT name FROM customers WHERE id NOT IN (SELECT customer_id FROM orders) ORDER BY name")
    assert rows == [("Meera",)]
    # an empty subquery: IN is false and NOT IN is true, even for NULL
    assert shop.query("SELECT COUNT(*) FROM customers WHERE id IN (SELECT id FROM orders WHERE id > 99)") == [(0,)]
    assert shop.query("SELECT COUNT(*) FROM customers WHERE NULL NOT IN (SELECT id FROM orders WHERE id > 99)") == [(3,)]


def test_scalar_and_exists_subqueries(shop):
    assert shop.query("SELECT id FROM orders WHERE amount = (SELECT MAX(amount) FROM orders)") == [(2,)]
    assert shop.query("SELECT (SELECT COUNT(*) FROM orders) AS n") == [(4,)]
    assert shop.query("SELECT (SELECT id FROM orders WHERE id > 99)") == [(None,)]
    assert shop.query("SELECT EXISTS (SELECT 1 FROM orders WHERE amount > 15), "
                      "NOT EXISTS (SELECT 1 FROM orders WHERE amount > 15)") == [(1, 0)]
    # nested subqueries
    assert shop.query("""SELECT name FROM customers WHERE id IN (
                            SELECT customer_id FROM orders WHERE amount = (SELECT MAX(amount) FROM orders))""") \
        == [("Asha",)]


def test_subquery_result_can_drive_an_index(shop):
    shop.execute("CREATE INDEX idx_amount ON orders (amount)")
    plan = "\n".join(r[0] for r in shop.query(
        "EXPLAIN SELECT id FROM orders WHERE amount = (SELECT MAX(amount) FROM orders)"))
    assert "IndexScan orders USING idx_amount (amount = 20.0)" in plan


def test_subqueries_in_update_and_delete(shop):
    assert shop.execute("UPDATE orders SET amount = 0 WHERE customer_id IN "
                        "(SELECT id FROM customers WHERE city = 'Pune')").rowcount == 1
    assert shop.execute("DELETE FROM orders WHERE customer_id NOT IN (SELECT id FROM customers)").rowcount == 1
    assert shop.query("SELECT id FROM orders ORDER BY id") == [(1,), (2,), (3,)]


def test_subquery_errors(shop):
    with pytest.raises(SchemaError, match="exactly one column"):
        shop.query("SELECT 1 FROM customers WHERE id IN (SELECT id, name FROM customers)")
    with pytest.raises(SchemaError, match="correlated"):
        shop.query("SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)")


# --------------------------------------------------------- differential
def _rand_subquery_query(rng):
    inner_where = f" WHERE {_rand_predicate(rng)}" if rng.random() < 0.8 else ""
    shape = rng.randrange(4)
    if shape == 0:
        neg = "NOT " if rng.random() < 0.4 else ""
        nulls = "" if rng.random() < 0.5 else " WHERE tid IS NOT NULL"  # NOT IN with a NULL is never true
        return f"SELECT id, a, b FROM t WHERE a {neg}IN (SELECT tid FROM u{nulls}) ORDER BY id"
    if shape == 1:
        return f"SELECT id, a FROM t WHERE a = (SELECT MAX(a) FROM t{inner_where}) ORDER BY id"
    if shape == 2:
        return f"SELECT COUNT(*), EXISTS (SELECT 1 FROM t{inner_where}) FROM u"
    neg = "NOT " if rng.random() < 0.5 else ""
    return f"SELECT id FROM t WHERE id {neg}IN (SELECT id FROM t{inner_where}) ORDER BY id"


@pytest.mark.parametrize("use_indexes", [False, True])
def test_random_subqueries_match_sqlite(path, use_indexes):
    rng = random.Random(7 + use_indexes)
    ours = picodb.connect(path)
    ref = sqlite3.connect(":memory:")
    for stmt in [SCHEMA, JOIN_SCHEMA] + (["CREATE INDEX ia ON t (a)"] if use_indexes else []):
        ours.execute(stmt)
        ref.execute(stmt)
    t_rows = [_rand_row(rng, i) for i in range(1, 201)]
    u_rows = [(i, rng.choice([None] + list(range(-20, 21))), rng.choice(WORDS)) for i in range(1, 101)]
    ours.execute("BEGIN")
    for r in t_rows:
        ours.execute("INSERT INTO t VALUES (?, ?, ?, ?)", r)
    for r in u_rows:
        ours.execute("INSERT INTO u VALUES (?, ?, ?)", r)
    ours.execute("COMMIT")
    ref.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", t_rows)
    ref.executemany("INSERT INTO u VALUES (?, ?, ?)", u_rows)
    for _ in range(200):
        sql = _rand_subquery_query(rng)
        _assert_same(sql, ours.query(sql), ref.execute(sql).fetchall())
    ours.close()
