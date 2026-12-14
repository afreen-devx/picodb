<p align="center">
  <img src="assets/banner.svg" alt="PicoDB: a relational database engine built from the bytes up, in pure Python" width="100%">
</p>

<p align="center">
  <img alt="Python 3.10+" src="https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white">
  <img alt="89 tests passing" src="https://img.shields.io/badge/tests-89%20passing-57D19A?style=flat-square">
  <img alt="Checked against SQLite" src="https://img.shields.io/badge/differential%20tests-2%2C500%20queries%20vs%20SQLite-6CC6FF?style=flat-square">
  <img alt="Zero dependencies" src="https://img.shields.io/badge/dependencies-0-F5B942?style=flat-square">
  <img alt="MIT License" src="https://img.shields.io/badge/license-MIT-A9B0C2?style=flat-square">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#how-the-planner-chooses-a-join-cost-model">Cost-based planner</a> ·
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#testing-strategy">Testing</a>
</p>

---

**PicoDB is a relational database engine built from scratch in pure Python, with no dependencies.** It has its own on-disk B+tree storage, a crash-safe write-ahead log, a SQL parser, and a query planner that picks indexes and join strategies, plus an interactive shell and a browser UI.

<p align="center">
  <img src="assets/plan.svg" alt="A PicoDB query plan, from SeqScan through an index join up to Sort" width="88%">
</p>

I built PicoDB to understand what happens under `db.execute(...)`. It has no SQLite underneath and uses no ORM or third-party packages. It goes all the way down to bytes in 4 KiB pages and `fsync`.

---

## Highlights

| Area | What it does |
|---|---|
| **Storage engine** | Fixed-size 4 KiB pages. An on-disk **B+tree** splits nodes by byte size and keeps leaves linked for range scans. The root page stays fixed, so a split never rewrites the catalog. |
| **Durability** | A **redo write-ahead log** with per-frame CRC32 checksums and a commit record. After a crash, a committed WAL is replayed and a torn one is discarded. Fault-injection tests prove both cases. |
| **Transactions** | `BEGIN` / `COMMIT` / `ROLLBACK`, plus **statement-level atomicity**. An undo log records each page touched, so a failed statement inside a transaction is rolled back without losing earlier work. |
| **SQL** | `CREATE/DROP TABLE`, `CREATE [UNIQUE] INDEX`, `INSERT`, `SELECT`, `UPDATE`, `DELETE`. Queries support `INNER`/`LEFT`/`CROSS` `JOIN` with table aliases and `t.*`, subqueries (`IN (SELECT …)`, scalar and `EXISTS`, including correlated ones), `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY` (by expression, alias or position), `LIMIT/OFFSET`, `IN`, `BETWEEN`, `LIKE`, `IS NULL`, aggregates and scalar functions. `?` parameters prevent SQL injection. |
| **Correctness** | Three-valued `NULL` logic. `PRIMARY KEY`, `UNIQUE` and `NOT NULL` constraints. Strict column types. Syntax errors report the line and column. |
| **Query planner** | Finds sargable predicates (`=`, `<`, `>=`, `BETWEEN`, constants on either side) and merges bounds on the same column into one range. It ranks unique equality above equality above range above a full scan. For each join it picks **index nested-loop**, **hash join** or **nested-loop**, using a **cost model** fitted from measurements: table sizes, B+tree heights and row estimates decide between an index and a hash table. `EXPLAIN` shows the chosen plan and the costs it compared. |
| **Executor** | Volcano/iterator model with SeqScan, IndexScan, three join operators, Filter, HashAggregate, Project, Sort and Limit. Rows stream through generators. |
| **Testing** | 89 tests, including **differential testing against SQLite**: 2,500 random queries (500 joins and 800 subqueries), with random writes in between, must give the same answers as SQLite, both with and without indexes. |

## Quick start

```bash
git clone https://github.com/afreen-devx/picodb && cd picodb
python -m picodb demo.db          # interactive shell (Python 3.10+)
python -m picodb.web demo.db      # PicoDB Studio in your browser
python -m picodb demo.db < examples/demo.sql
python -m pytest                  # run the test suite
python bench/benchmark.py         # run the benchmarks
python bench/join_crossover.py    # measure where hash join beats index join
```

Use it as a library:

```python
import picodb

with picodb.connect("app.db") as db:
    db.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT)")
    db.execute("INSERT INTO notes VALUES (?, ?)", (1, "hello"))
    print(db.query("SELECT body FROM notes WHERE id = ?", (1,)))   # [('hello',)]
```

**PicoDB Studio** (`picodb/web.py`) is a small browser UI built on the standard library's `http.server`. It has a SQL editor, a results table, the query plan drawn as a tree, and a sidebar with each table's columns, row count and B+tree height. Click **Load sample data**, then try the example buttons.

Shell meta-commands: `.tables`, `.schema [table]`, `.stats [table]` (B+tree height, page counts, I/O counters), `.timer on`, `.read file.sql`.

## Architecture

<p align="center">
  <img src="assets/architecture.svg" alt="Architecture: lexer, parser, subqueries, planner, executor, B+tree, pager and WAL" width="88%">
</p>

| Module | Lines | Responsibility |
|---|---:|---|
| `codec.py` | ~85 | Tagged binary encoding for values, rows and nodes |
| `pager.py` | ~255 | Page I/O, LRU cache, WAL commit protocol, crash recovery, savepoints |
| `btree.py` | ~220 | Insert with byte-balanced splits, lazy delete, point get, range scan |
| `catalog.py` | ~125 | Table and index metadata (stored in its own B+tree) and row counts for the planner |
| `lexer.py`, `parser.py`, `sqlast.py` | ~680 | SQL to AST, with precise error positions |
| `expr.py` | ~300 | Evaluation, NULL semantics, total ordering, aggregates |
| `planner.py` | ~610 | Name resolution, access paths, row estimates, cost-based join selection, Volcano-style operators |
| `database.py` | ~470 | Statement dispatch, subqueries (plain and correlated), DML/DDL, constraints, transactions |
| `cli.py` | ~140 | Interactive shell |
| `web.py` | ~370 | PicoDB Studio: browser UI with query plan visualisation |

### How a commit stays crash-safe

```mermaid
sequenceDiagram
    participant DB as Database
    participant P as Pager
    participant W as db-wal
    participant F as db file
    DB->>P: commit()
    P->>W: write frames (page_no, crc32, 4 KiB page)…
    P->>W: write COMMIT record (chained CRC, frame count)
    P->>W: fsync  ← commit point
    P->>F: copy pages into place, fsync
    P->>W: delete WAL
    Note over P,W: On open: valid COMMIT record → replay (redo)<br/>missing / torn / bad CRC → discard
```

If the process dies **before** the commit point, the WAL fails validation and the old state remains. If it dies **after**, the next open replays the WAL. Either way the file ends up at a transaction boundary. `tests/test_recovery.py` checks both cases by injecting crashes at each stage.

### How joins work

Joins form a left-deep tree: `FROM a JOIN b ON … JOIN c ON …` becomes `Join(Join(Scan a, b), c)`. For each joined table, the planner looks in the `ON` clause for an equality between a column of the new table and an expression that uses only tables already joined:

```
picodb> EXPLAIN SELECT c.name, SUM(o.amount) FROM orders o
   ...>   JOIN customers c ON c.id = o.customer_id GROUP BY c.name;
Project (c.name, SUM(o.amount))
  -> HashAggregate BY (c.name) [SUM(o.amount)]
    -> IndexNestedLoopJoin customers AS c USING __pk_customers_id ON c.id = o.customer_id
       [est. 8 outer rows: index cost 24 beats hash 34]
      -> SeqScan orders AS o
```

| Strategy | Chosen when | Cost |
|---|---|---|
| IndexNestedLoopJoin | equality on an **indexed** column, when the cost model says it's cheaper | one B+tree probe per outer row |
| HashJoin | equality with no index, or when the cost model says it's cheaper | one scan to build a hash table, then O(1) probes |
| NestedLoopJoin | any other condition (`<`, `OR`, …) or `CROSS JOIN` | outer × inner (inner side materialized once) |

Each strategy only produces *candidate* rows. A shared base class rechecks the full `ON` condition and adds NULL padding for unmatched `LEFT JOIN` rows, so all three strategies follow the same rules. Column names are resolved before execution. An unqualified name that exists in two tables is rejected as ambiguous, and an `ON` clause cannot refer to a table that is joined later.

### How the planner chooses a join (cost model)

When an equality join could use an index, the planner estimates both strategies and picks the cheaper:

```
index cost = outer rows × (index height + table height) × 1.5
hash cost  = inner rows × 1.46  +  outer rows × 3.5
```

- **Outer rows** are estimated from the first table's access path: a unique match is 1 row, and a numeric range is interpolated between the index's minimum and maximum (`id <= 500` out of ids 1–20,000 gives about 500).
- **Inner rows** come from row counts that the catalog keeps up to date on every `INSERT` and `DELETE`.
- **Heights** come from walking each B+tree's leftmost path, a few page reads.

<p align="center">
  <img src="assets/crossover.svg" alt="Index join is faster below about 5,000 outer rows, hash join above" width="88%">
</p>

The constants (microseconds per step) were fitted from `bench/join_crossover.py`, which forces each strategy and times it. On 20,000 users the planner picks the faster strategy at every size measured:

| Orders joined | Index join | Hash join | Faster | Planner picks |
|---:|---:|---:|---|---|
| 100 | 1.1 ms | 33.7 ms | index | index |
| 1,000 | 12.0 ms | 35.0 ms | index | index |
| 4,000 | 47.8 ms | 49.7 ms | index | index |
| 6,000 | 68.9 ms | 62.6 ms | hash | hash |
| 20,000 | 232.5 ms | 152.5 ms | hash | hash |

The crossover sits at about 5,000 outer rows: below it, one index lookup per row is cheaper than hashing the whole inner table. `EXPLAIN` prints the estimate and both costs, so the choice is never a mystery.

### How subqueries work

Before a statement is planned, each subquery runs once and its result is spliced in as constants: `x IN (SELECT …)` becomes `x IN (v1, v2, …)`, a scalar `(SELECT …)` becomes its value (NULL if it returns no rows) and `EXISTS (…)` becomes 1 or 0. Because the result is a plain constant, the planner can still use an index:

```
picodb> EXPLAIN SELECT id FROM orders WHERE amount = (SELECT MAX(amount) FROM orders);
| Project (id)                                                       |
|   -> Filter (amount = 4200.0)                                      |
|     -> IndexScan orders USING idx_orders_amount (amount = 4200.0)  |
```

A **correlated** subquery refers to the outer query, so it can't run just once:

```sql
SELECT c.name FROM customers c
WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id);
```

PicoDB finds the columns that the subquery's own tables don't provide (`c.id` here), and wraps the subquery in a node that runs it for each outer row, with those columns filled in as constants. Results are cached by the outer values they read: if 1,000 orders each compare themselves with their customer's average (`WHERE customer_id = o.customer_id`), and there are 50 customers, the subquery runs 50 times, not 1,000. `EXPLAIN` shows it as `Filter (EXISTS (correlated subquery))`.

### How indexes stay consistent with table scans

Every index key is `(sort_key(value), rowid)`. The same `sort_key` total ordering (NULL < numbers < text, as in SQLite) is used for `=`, `<`, `ORDER BY`, `GROUP BY` and index layout. Because of this, an index range scan returns exactly the rows that the equivalent comparison would accept. The planner also reapplies the full `WHERE` clause on top of every index scan, so the index only has to return a superset of the matching rows. That keeps the planner simple and makes it hard to break. The differential tests check this on every run.

## Design decisions and trade-offs

- **Split by bytes, not by entry count.** Rows have variable length, so a split splits a node's encoded size in half. Entries are capped at ¼ page, which guarantees that both halves fit.
- **Fixed root page.** When the root splits, its contents move to a new page and the root becomes the parent. Table and index roots never change, so the catalog is written only at `CREATE`.
- **Lazy deletes (no merging).** Search stays correct because separator keys remain valid bounds. The cost is under-filled pages after heavy deletes. Many production B-trees make the same choice and leave cleanup to vacuum or compaction.
- **Redo-only WAL plus in-memory dirty pages.** Uncommitted data never reaches the main file, so rollback costs O(1) and recovery never needs undo. The trade-off is that a transaction's dirty pages must fit in memory.
- **Undo-log savepoints for statement atomicity.** Each statement records only the previous versions of pages it touches. This costs O(pages touched), not O(transaction size). A failing `INSERT ... VALUES (...), (...)` leaves no partial rows.
- **Materialize before mutating.** `UPDATE` and `DELETE` collect their target rows first, which avoids the classic [Halloween problem](https://en.wikipedia.org/wiki/Halloween_Problem) when the updated column is indexed.
- **Decoded-node cache keyed by page identity.** Parsed nodes are cached as long as the underlying page bytes object has not changed, and the cache is cleared on rollback. Reads avoid repeated decoding without any risk of stale data.

## Benchmarks

<p align="center">
  <img src="assets/lookup.svg" alt="Point lookup: 36.86 ms without an index, 0.09 ms with one, 415 times faster" width="88%">
</p>

`python bench/benchmark.py` on a cloud VM with Python 3.13 and 20,000 rows:

| Operation | Time | Throughput |
|---|---:|---:|
| Insert 20,000 rows (1 transaction) | 4.09 s | 4,889 rows/s |
| CREATE INDEX on 20,000 rows | 2.15 s | |
| Point lookup via PRIMARY KEY index | 0.10 ms | 10,450 queries/s |
| Point lookup, no index (full scan) | 36.86 ms | 27.1 queries/s |
| Same lookup after CREATE INDEX | 0.09 ms | **415x faster** |
| Range scan via index (~4% of rows) | 4.28 ms | |
| GROUP BY + ORDER BY over all rows | 43.54 ms | |
| Join all 20,000 orders to users (planner picks HashJoin) | 149.73 ms | 133,574 rows/s |
| Join 500 orders to users (planner picks IndexNestedLoopJoin) | 7.21 ms | |
| 100 autocommit inserts (fsync each) | 0.42 ms | 2,358 commits/s |

The two join rows show the cost model at work on the same tables: joining every order, building one hash table beats 20,000 separate B+tree lookups; joining 500 orders, the index wins, and the planner switches on its own. Timings vary by a few tens of percent from run to run on a shared machine.

These numbers show the main point of the project: an index turns an O(n) scan into an O(log n) lookup, and batching writes in one transaction avoids an fsync per statement. Absolute numbers depend on the Python interpreter and the disk. The engine is pure Python and makes no attempt to compete with C databases.

## Testing strategy

| Suite | What it proves |
|---|---|
| `test_storage.py` | Codec round-trips. **Model-based B+tree tests**: 6,000 random inserts, updates and deletes across 5 seeds, checked against a Python `dict` and then re-checked after reopening the file. |
| `test_recovery.py` | Crash after WAL commit is replayed. A torn WAL is discarded. A crash during DDL keeps the old schema. A garbage WAL is ignored. Data persists across reopen. |
| `test_sql.py` | Parser errors with positions, NULL logic, operators, aggregates, GROUP BY/HAVING, constraints, types, parameters (including an injection attempt), transactions, statement atomicity, planner choices, joins (inner, left, anti-join, self, three-way, `t.*`, ambiguity errors, strategy selection). |
| `test_differential.py` | **1,700 random queries checked against SQLite**: 1,200 single-table queries with random `UPDATE`/`DELETE` between them, and 500 random `INNER`/`LEFT` joins (including NULL keys and non-equi conditions), each run with and without indexes. The tests also confirm that every join strategy and index path was actually exercised. |
| `test_cost_planner.py` | Row counts stay correct through inserts, deletes and rollback; range estimates interpolate between an index's min and max; a full join picks a hash join, a selective one picks the index, small tables prefer the index, and both strategies return identical rows. |
| `test_subqueries.py` | `IN`, `NOT IN` (including the NULL edge cases), scalar and `EXISTS` subqueries, correlated subqueries (`EXISTS`, `NOT EXISTS`, per-row aggregates, inside `UPDATE`), index use on a subquery's result, and **800 more random subqueries checked against SQLite**, half of them correlated. |

Run the whole suite with `python -m pytest` (Python 3.10+, no other dependencies). It finishes in about 15 seconds.

## Limitations and roadmap

These are known gaps, each a natural next step:

- [x] `JOIN`s: index nested-loop, hash join and nested-loop, with `INNER`/`LEFT`/`CROSS`
- [ ] Push `WHERE` predicates below joins, and reorder joins
- [x] Subqueries: `IN (SELECT …)`, scalar and `EXISTS`
- [x] Correlated subqueries, cached per distinct outer value
- [ ] Rewrite correlated subqueries into joins (decorrelation)
- [ ] Free-page list, so pages from `DROP` and deletes are reused, plus `VACUUM`
- [ ] Node merging and rebalancing on delete
- [x] Cost-based join selection from row counts, B+tree heights and range interpolation
- [ ] Histograms and distinct-value counts, for better estimates on skewed data
- [ ] Overflow pages for rows larger than 1 KiB
- [ ] Concurrency: a reader/writer lock or MVCC snapshots
- [ ] Bulk-loading B+trees bottom-up for faster `CREATE INDEX`

## License

MIT
