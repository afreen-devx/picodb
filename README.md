# PicoDB

**A relational database engine built from scratch in pure Python, with no dependencies.** It has its own on-disk B+tree storage, a crash-safe write-ahead log, a SQL parser, and a query planner that picks indexes, plus an interactive shell.

```
picodb> CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT UNIQUE, age INTEGER);
picodb> CREATE INDEX idx_age ON users (age);
picodb> EXPLAIN SELECT name FROM users WHERE age BETWEEN 30 AND 50 AND name LIKE 'a%';
+-----------------------------------------------------------------------+
| plan                                                                  |
+-----------------------------------------------------------------------+
| Project (name)                                                        |
|   -> Filter (age BETWEEN 30 AND 50 AND name LIKE 'a%')                |
|     -> IndexScan users USING idx_age (age >= 30 AND age <= 50)        |
+-----------------------------------------------------------------------+
```

I built PicoDB to understand what happens under `db.execute(...)`. It has no SQLite underneath and uses no ORM or third-party packages. It goes all the way down to bytes in 4 KiB pages and `fsync`.

---

## Highlights

| Area | What it does |
|---|---|
| **Storage engine** | Fixed-size 4 KiB pages. An on-disk **B+tree** splits nodes by byte size and keeps leaves linked for range scans. The root page stays fixed, so a split never rewrites the catalog. |
| **Durability** | A **redo write-ahead log** with per-frame CRC32 checksums and a commit record. After a crash, a committed WAL is replayed and a torn one is discarded. Fault-injection tests prove both cases. |
| **Transactions** | `BEGIN` / `COMMIT` / `ROLLBACK`, plus **statement-level atomicity**. An undo log records each page touched, so a failed statement inside a transaction is rolled back without losing earlier work. |
| **SQL** | `CREATE/DROP TABLE`, `CREATE [UNIQUE] INDEX`, `INSERT`, `SELECT`, `UPDATE`, `DELETE`. Queries support `WHERE`, `GROUP BY`, `HAVING`, `ORDER BY` (by expression, alias or position), `LIMIT/OFFSET`, `IN`, `BETWEEN`, `LIKE`, `IS NULL`, aggregates and scalar functions. `?` parameters prevent SQL injection. |
| **Correctness** | Three-valued `NULL` logic. `PRIMARY KEY`, `UNIQUE` and `NOT NULL` constraints. Strict column types. Syntax errors report the line and column. |
| **Query planner** | Finds sargable predicates (`=`, `<`, `>=`, `BETWEEN`, constants on either side) and merges bounds on the same column into one range. It ranks unique equality above equality above range above a full scan. `EXPLAIN` shows the chosen plan. |
| **Executor** | Volcano/iterator model with SeqScan, IndexScan, Filter, HashAggregate, Project, Sort and Limit operators. Rows stream through generators. |
| **Testing** | 63 tests, including **differential testing against SQLite**: 1,200 random queries with interleaved random writes must give the same answers as SQLite, both with and without indexes. |

## Quick start

```bash
git clone <your-repo-url> picodb && cd picodb
python -m picodb demo.db          # interactive shell (Python 3.10+)
python -m picodb demo.db < examples/demo.sql
python -m pytest                  # run the test suite
python bench/benchmark.py         # run the benchmarks
```

Use it as a library:

```python
import picodb

with picodb.connect("app.db") as db:
    db.execute("CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, body TEXT)")
    db.execute("INSERT INTO notes VALUES (?, ?)", (1, "hello"))
    print(db.query("SELECT body FROM notes WHERE id = ?", (1,)))   # [('hello',)]
```

Shell meta-commands: `.tables`, `.schema [table]`, `.stats [table]` (B+tree height, page counts, I/O counters), `.timer on`, `.read file.sql`.

## Architecture

```mermaid
flowchart TD
    A[SQL text] --> B[Lexer<br/><code>lexer.py</code>]
    B --> C[Recursive-descent parser<br/><code>parser.py</code> → AST]
    C --> D[Planner<br/><code>planner.py</code>]
    D -->|access path choice| E[Operator tree<br/>Scan → Filter → Aggregate → Project → Sort → Limit]
    E --> F[Expression evaluator<br/><code>expr.py</code> 3-valued logic]
    E --> G[B+tree<br/><code>btree.py</code>]
    H[Catalog<br/><code>catalog.py</code>] --> G
    G --> I[Pager + page cache<br/><code>pager.py</code>]
    I --> J[(db file)]
    I --> K[(db-wal)]
```

| Module | Lines | Responsibility |
|---|---:|---|
| `codec.py` | ~85 | Tagged binary encoding for values, rows and nodes |
| `pager.py` | ~255 | Page I/O, LRU cache, WAL commit protocol, crash recovery, savepoints |
| `btree.py` | ~220 | Insert with byte-balanced splits, lazy delete, point get, range scan |
| `catalog.py` | ~115 | Table and index metadata, stored in its own B+tree |
| `lexer.py`, `parser.py`, `sqlast.py` | ~680 | SQL to AST, with precise error positions |
| `expr.py` | ~300 | Evaluation, NULL semantics, total ordering, aggregates |
| `planner.py` | ~340 | Access-path selection and Volcano-style operators |
| `database.py` | ~365 | Statement dispatch, DML/DDL, constraints, transactions |
| `cli.py` | ~140 | Interactive shell |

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

`python bench/benchmark.py` on a cloud VM with Python 3.13 and 20,000 rows:

| Operation | Time | Throughput |
|---|---:|---:|
| Insert 20,000 rows (1 transaction) | 3.91 s | 5,121 rows/s |
| CREATE INDEX on 20,000 rows | 2.24 s | |
| Point lookup via PRIMARY KEY index | 0.07 ms | 14,662 queries/s |
| Point lookup, no index (full scan) | 21.97 ms | 45.5 queries/s |
| Same lookup after CREATE INDEX | 0.06 ms | **354x faster** |
| Range scan via index (~4% of rows) | 3.05 ms | |
| GROUP BY + ORDER BY over all rows | 29.47 ms | |
| 100 autocommit inserts (fsync each) | 0.45 ms | 2,232 commits/s |

These numbers show the main point of the project: an index turns an O(n) scan into an O(log n) lookup, and batching writes in one transaction avoids an fsync per statement. Absolute numbers depend on the Python interpreter and the disk. The engine is pure Python and makes no attempt to compete with C databases.

## Testing strategy

| Suite | What it proves |
|---|---|
| `test_storage.py` | Codec round-trips. **Model-based B+tree tests**: 6,000 random inserts, updates and deletes across 5 seeds, checked against a Python `dict` and then re-checked after reopening the file. |
| `test_recovery.py` | Crash after WAL commit is replayed. A torn WAL is discarded. A crash during DDL keeps the old schema. A garbage WAL is ignored. Data persists across reopen. |
| `test_sql.py` | Parser errors with positions, NULL logic, operators, aggregates, GROUP BY/HAVING, constraints, types, parameters (including an injection attempt), transactions, statement atomicity, planner choices. |
| `test_differential.py` | **1,200 random queries checked against SQLite**, with and without indexes, with random `UPDATE`/`DELETE` between them. The test also confirms that more than 150 of the queries actually used an index. |

CI runs the suite on Python 3.10–3.13 (`.github/workflows/ci.yml`).

## Limitations and roadmap

These are known gaps, each a natural next step:

- [ ] `JOIN`s (nested-loop first, then index nested-loop and hash join)
- [ ] Free-page list, so pages from `DROP` and deletes are reused, plus `VACUUM`
- [ ] Node merging and rebalancing on delete
- [ ] Cost-based planning using table statistics (row counts, histograms)
- [ ] Overflow pages for rows larger than 1 KiB
- [ ] Concurrency: a reader/writer lock or MVCC snapshots
- [ ] Bulk-loading B+trees bottom-up for faster `CREATE INDEX`

## License

MIT
