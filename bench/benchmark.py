"""Micro-benchmarks: python bench/benchmark.py [N_ROWS]

Measures bulk insert, point lookups with and without an index, range scans,
joins (with the strategy the cost-based planner picks), and the cost of durable
(fsync'ed) autocommit writes vs. one transaction. For the join crossover itself,
see bench/join_crossover.py.
"""

import os
import random
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import picodb  # noqa: E402


def timed(fn, repeat=1):
    t0 = time.perf_counter()
    for _ in range(repeat):
        fn()
    return (time.perf_counter() - t0) / repeat


def main(n=20_000):
    rng = random.Random(42)
    d = tempfile.mkdtemp()
    db = picodb.connect(os.path.join(d, "bench.db"))
    db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, age INTEGER, bio TEXT)")
    rows = [(i, f"user{i}@example.com", rng.randint(18, 90), "lorem ipsum " * rng.randint(1, 8))
            for i in range(1, n + 1)]
    results = []

    def bulk():
        db.execute("BEGIN")
        for r in rows:
            db.execute("INSERT INTO users VALUES (?, ?, ?, ?)", r)
        db.execute("COMMIT")
    t = timed(bulk)
    results.append((f"Insert {n:,} rows (1 transaction)", t, f"{n / t:,.0f} rows/s"))

    t = timed(lambda: db.execute("CREATE INDEX idx_age ON users (age)"))
    results.append((f"CREATE INDEX on {n:,} rows", t, ""))

    probes = [rng.randint(1, n) for _ in range(2000)]
    t = timed(lambda: [db.query("SELECT email FROM users WHERE id = ?", (p,)) for p in probes])
    results.append(("Point lookup via PRIMARY KEY index", t / len(probes), f"{len(probes) / t:,.0f} queries/s"))

    emails = [f"user{p}@example.com" for p in probes[:20]]
    t = timed(lambda: [db.query("SELECT id FROM users WHERE email = ?", (e,)) for e in emails])
    seq = t / len(emails)
    results.append(("Point lookup, no index (full scan)", seq, f"{len(emails) / t:,.1f} queries/s"))

    db.execute("CREATE INDEX idx_email ON users (email)")
    t = timed(lambda: [db.query("SELECT id FROM users WHERE email = ?", (e,)) for e in emails * 50])
    idx = t / (len(emails) * 50)
    results.append(("Same lookup after CREATE INDEX", idx, f"{seq / idx:,.0f}x faster"))

    t = timed(lambda: db.query("SELECT COUNT(*) FROM users WHERE age BETWEEN 30 AND 32"), repeat=20)
    results.append(("Range scan via index (~4% of rows)", t, ""))

    t = timed(lambda: db.query("SELECT age, COUNT(*), AVG(id) FROM users GROUP BY age ORDER BY 2 DESC"), repeat=3)
    results.append(("GROUP BY + ORDER BY over all rows", t, ""))

    db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, user_email TEXT, total REAL)")
    db.execute("BEGIN")
    for i in range(1, n + 1):
        u = rng.randint(1, n)
        db.execute("INSERT INTO orders VALUES (?, ?, ?, ?)", (i, u, f"user{u}@example.com", rng.uniform(1, 500)))
    db.execute("COMMIT")

    def strategy(sql):
        plan = " ".join(r[0] for r in db.query("EXPLAIN " + sql))
        return "HashJoin" if "HashJoin" in plan else "IndexNestedLoopJoin"

    q = "SELECT u.age, COUNT(*), SUM(o.total) FROM orders o JOIN users u ON u.id = o.user_id GROUP BY u.age"
    t = timed(lambda: db.query(q))
    results.append((f"Join all {n:,} orders to users (planner picks {strategy(q)})", t, f"{n / t:,.0f} rows/s"))
    q = ("SELECT u.age, COUNT(*), SUM(o.total) FROM orders o JOIN users u ON u.id = o.user_id "
         "WHERE o.id <= 500 GROUP BY u.age")
    t = timed(lambda: db.query(q), repeat=5)
    results.append((f"Join 500 orders to users (planner picks {strategy(q)})", t, ""))

    db.execute("CREATE TABLE log (x INTEGER)")
    k = 100
    t = timed(lambda: [db.execute("INSERT INTO log VALUES (?)", (i,)) for i in range(k)])
    results.append((f"{k} autocommit inserts (fsync each)", t / k, f"{k / t:,.0f} commits/s"))

    db.close()
    print(f"PicoDB benchmark — Python {sys.version.split()[0]}, {n:,} rows\n")
    print("| Operation | Time | Throughput |")
    print("|---|---:|---:|")
    for name, secs, note in results:
        shown = f"{secs * 1000:.2f} ms" if secs < 1 else f"{secs:.2f} s"
        print(f"| {name} | {shown} | {note} |")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 20_000)
