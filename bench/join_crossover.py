"""Measure where a hash join starts beating an index join: python bench/join_crossover.py

Joins a growing number of orders to 20,000 users, forcing each strategy in turn,
and prints the measured times next to what the planner's cost model predicts.
This is the experiment the constants in picodb/planner.py were fitted from.
"""

import os
import random
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import picodb  # noqa: E402
import picodb.planner as pl  # noqa: E402

N = 20_000


def best_of(fn, runs=3):
    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        times.append(time.perf_counter() - t0)
    return min(times) * 1000


def main():
    rng = random.Random(3)
    db = picodb.connect(os.path.join(tempfile.mkdtemp(), "crossover.db"))
    db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, age INTEGER)")
    db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, total REAL)")
    db.execute("BEGIN")
    for i in range(1, N + 1):
        db.execute("INSERT INTO users VALUES (?, ?)", (i, rng.randint(18, 90)))
        db.execute("INSERT INTO orders VALUES (?, ?, ?)", (i, rng.randint(1, N), rng.uniform(1, 500)))
    db.execute("COMMIT")
    pk = db.catalog.indexes["__pk_users_id"]
    original = pl.choose_join

    def forced(kind):
        def choose(pager, catalog, scope, left, left_aliases, table, alias, join):
            node = original(pager, catalog, scope, left, left_aliases, table, alias, join)
            if kind == "hash" and isinstance(node, pl.IndexNestedLoopJoin):
                return pl.HashJoin(left, pager, table, alias, join.on, join.kind, f"{alias}.id", node.left_expr)
            if kind == "index" and isinstance(node, pl.HashJoin):
                return pl.IndexNestedLoopJoin(left, pager, table, alias, join.on, join.kind, pk, node.left_expr)
            return node
        return choose

    print(f"Joining M orders to {N:,} users\n")
    print("| Outer rows | Index join | Hash join | Faster | Planner picks |")
    print("|---:|---:|---:|---|---|")
    for m in (100, 1000, 2000, 4000, 6000, 10000, 20000):
        sql = f"SELECT COUNT(*) FROM orders o JOIN users u ON u.id = o.user_id WHERE o.id <= {m}"
        times = {}
        for kind in ("index", "hash"):
            pl.choose_join = forced(kind)
            times[kind] = best_of(lambda: db.query(sql))
        pl.choose_join = original
        plan = " ".join(r[0] for r in db.query("EXPLAIN " + sql))
        picked = "hash" if "HashJoin" in plan else "index"
        faster = "index" if times["index"] < times["hash"] else "hash"
        print(f"| {m:,} | {times['index']:.1f} ms | {times['hash']:.1f} ms | {faster} | {picked} |")
    db.close()


if __name__ == "__main__":
    main()
