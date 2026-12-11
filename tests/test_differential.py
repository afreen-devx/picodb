"""Differential testing: run thousands of random queries against PicoDB and
SQLite (the reference implementation, from Python's standard library) and
require identical answers.

This catches whole classes of bugs that hand-written examples miss —
NULL handling, index range boundaries, sort stability, aggregate edge cases.
"""

import math
import random
import sqlite3

import pytest

import picodb

SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b TEXT, c REAL)"
WORDS = ["apple", "banana", "cherry", "date", "elder", "fig", "grape", None]


def _rand_row(rng, i):
    a = rng.choice([None] + list(range(-20, 21)))
    return (i, a, rng.choice(WORDS), rng.choice([None, rng.uniform(-100, 100)]))


def _rand_predicate(rng, depth=0):
    if depth < 2 and rng.random() < 0.35:
        op = rng.choice(["AND", "OR"])
        return f"({_rand_predicate(rng, depth + 1)} {op} {_rand_predicate(rng, depth + 1)})"
    kind = rng.randrange(8)
    k = rng.randint(-22, 22)
    if kind == 0:
        return f"a {rng.choice(['=', '!=', '<', '<=', '>', '>='])} {k}"
    if kind == 1:
        return f"{k} {rng.choice(['<', '>=', '='])} a"
    if kind == 2:
        lo = rng.randint(-20, 15)
        return f"a {'NOT ' if rng.random() < 0.2 else ''}BETWEEN {lo} AND {lo + rng.randint(0, 10)}"
    if kind == 3:
        return f"b {rng.choice(['=', '<', '>='])} '{rng.choice(WORDS[:-1])}'"
    if kind == 4:
        return f"{rng.choice('abc')} IS {'NOT ' if rng.random() < 0.5 else ''}NULL"
    if kind == 5:
        return f"b LIKE '{rng.choice(['%a%', 'b%', '_ig', '%e'])}'"
    if kind == 6:
        return f"a IN ({', '.join(str(rng.randint(-20, 20)) for _ in range(3))})"
    return f"c {rng.choice(['<', '>'])} {rng.uniform(-50, 50):.3f}"


def _rand_query(rng):
    where = f" WHERE {_rand_predicate(rng)}" if rng.random() < 0.9 else ""
    shape = rng.randrange(3)
    if shape == 0:
        limit = f" LIMIT {rng.randint(0, 30)}" if rng.random() < 0.3 else ""
        return f"SELECT id, a, b, c FROM t{where} ORDER BY id{limit}"
    if shape == 1:
        return f"SELECT COUNT(*), COUNT(a), SUM(a), MIN(a), MAX(b), MIN(c) FROM t{where}"
    return f"SELECT b, COUNT(*), SUM(a), MAX(a) FROM t{where} GROUP BY b ORDER BY b"


def _same(x, y):
    if isinstance(x, float) or isinstance(y, float):
        return x is not None and y is not None and math.isclose(x, y, rel_tol=1e-9, abs_tol=1e-9)
    return x == y


def _assert_same(sql, ours, ref):
    assert len(ours) == len(ref), f"row count differs for: {sql}"
    for r1, r2 in zip(ours, ref):
        assert all(_same(x, y) for x, y in zip(r1, r2)), f"{sql}\n ours: {r1}\n ref:  {r2}"


@pytest.mark.parametrize("use_indexes", [False, True])
def test_random_queries_match_sqlite(path, use_indexes):
    rng = random.Random(1234 + use_indexes)
    ours = picodb.connect(path)
    ref = sqlite3.connect(":memory:")
    ours.execute(SCHEMA)
    ref.execute(SCHEMA)
    if use_indexes:
        for stmt in ("CREATE INDEX ia ON t (a)", "CREATE INDEX ib ON t (b)", "CREATE INDEX ic ON t (c)"):
            ours.execute(stmt)
            ref.execute(stmt)

    rows = [_rand_row(rng, i) for i in range(1, 801)]
    ours.execute("BEGIN")
    for r in rows:
        ours.execute("INSERT INTO t VALUES (?, ?, ?, ?)", r)
    ours.execute("COMMIT")
    ref.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", rows)

    index_plans = 0
    for step in range(600):
        sql = _rand_query(rng)
        if use_indexes:
            index_plans += any("IndexScan" in r[0] for r in ours.query("EXPLAIN " + sql))
        _assert_same(sql, ours.query(sql), ref.execute(sql).fetchall())
        if step % 50 == 0:  # interleave writes so indexes are maintained under churn
            pred = _rand_predicate(rng)
            mutation = rng.choice([
                f"DELETE FROM t WHERE {pred}",
                f"UPDATE t SET a = a + 1 WHERE {pred}",
                f"UPDATE t SET b = 'fig', c = NULL WHERE {pred}",
            ])
            ours.execute(mutation)
            ref.execute(mutation)
    if use_indexes:  # make sure the index code paths were really exercised
        assert index_plans > 150
    ours.close()


# ------------------------------------------------------------------- joins
JOIN_SCHEMA = "CREATE TABLE u (id INTEGER PRIMARY KEY, tid INTEGER, w TEXT)"


def _rand_join_query(rng):
    kind = rng.choice(["JOIN", "LEFT JOIN", "INNER JOIN"])
    on = rng.choice([
        "u.tid = t.id",
        "t.id = u.tid",
        "u.tid = t.a",                       # non-key column, contains NULLs
        f"u.tid = t.id AND u.w {rng.choice(['=', '!='])} '{rng.choice(WORDS[:-1])}'",
        "u.tid < t.a AND t.a < 0",           # non-equi -> nested loop
    ])
    where = f" WHERE {_rand_predicate(rng)}" if rng.random() < 0.6 else ""
    shape = rng.randrange(3)
    if shape == 0:
        return f"SELECT t.id, u.id, t.a, t.b, u.w FROM t {kind} u ON {on}{where} ORDER BY t.id, u.id"
    if shape == 1:
        return (f"SELECT t.b, COUNT(*), COUNT(u.id), SUM(u.tid), MAX(u.w) FROM t {kind} u ON {on}{where} "
                f"GROUP BY t.b ORDER BY t.b")
    return f"SELECT COUNT(*), MIN(u.w), SUM(t.a) FROM t {kind} u ON {on}{where}"


@pytest.mark.parametrize("use_indexes", [False, True])
def test_random_joins_match_sqlite(path, use_indexes):
    rng = random.Random(99 + use_indexes)
    ours = picodb.connect(path)
    ref = sqlite3.connect(":memory:")
    for stmt in [SCHEMA, JOIN_SCHEMA] + (["CREATE INDEX ia ON t (a)", "CREATE INDEX itid ON u (tid)"]
                                         if use_indexes else []):
        ours.execute(stmt)
        ref.execute(stmt)
    t_rows = [_rand_row(rng, i) for i in range(1, 151)]
    u_rows = [(i, rng.choice([None] + list(range(-20, 160))), rng.choice(WORDS)) for i in range(1, 301)]
    ours.execute("BEGIN")
    for r in t_rows:
        ours.execute("INSERT INTO t VALUES (?, ?, ?, ?)", r)
    for r in u_rows:
        ours.execute("INSERT INTO u VALUES (?, ?, ?)", r)
    ours.execute("COMMIT")
    ref.executemany("INSERT INTO t VALUES (?, ?, ?, ?)", t_rows)
    ref.executemany("INSERT INTO u VALUES (?, ?, ?)", u_rows)

    strategies = set()
    for _ in range(250):
        sql = _rand_join_query(rng)
        words = {w for r in ours.query("EXPLAIN " + sql) for w in r[0].split()}
        strategies |= words & {"IndexNestedLoopJoin", "HashJoin", "NestedLoopJoin"}
        _assert_same(sql, ours.query(sql), ref.execute(sql).fetchall())
    expected = {"IndexNestedLoopJoin", "NestedLoopJoin"} if use_indexes else {"HashJoin", "NestedLoopJoin"}
    assert expected <= strategies
    ours.close()
