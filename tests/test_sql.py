"""End-to-end SQL behaviour."""

import pytest

from picodb import (ConstraintError, PicoDBError, SchemaError, SQLSyntaxError,
                    TransactionError, TypeMismatch)
from picodb.parser import parse


@pytest.fixture
def people(db):
    db.execute("""
        CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                             city TEXT, age INTEGER, score REAL);
        INSERT INTO people VALUES
            (1, 'Ada',    'London', 36, 91.5),
            (2, 'Linus',  'Helsinki', 54, 88.0),
            (3, 'Grace',  'New York', 85, NULL),
            (4, 'Alan',   'London', 41, 77.25),
            (5, 'Barbara','New York', 30, 95.0);
    """)
    return db


# ---------------------------------------------------------------- parsing
def test_parser_handles_multiple_statements_and_comments():
    stmts = parse("-- comment\nSELECT 1; SELECT 'it''s';;")
    assert len(stmts) == 2


@pytest.mark.parametrize("sql", [
    "SELEC 1", "SELECT * FROM", "SELECT (1", "INSERT INTO t VALUES 1",
    "CREATE TABLE t (a BLOBBY)", "SELECT 'unterminated", "SELECT 1 2 3", "SELECT 12abc",
])
def test_syntax_errors(db, sql):
    with pytest.raises(SQLSyntaxError):
        db.execute(sql)


def test_syntax_error_reports_position(db):
    with pytest.raises(SQLSyntaxError, match=r"line 2, column 13"):
        db.execute("SELECT *\nFROM t WHERE")


# ----------------------------------------------------------------- queries
def test_select_where_order_limit(people):
    rows = people.query("SELECT name FROM people WHERE city = 'London' OR age > 80 ORDER BY name")
    assert rows == [("Ada",), ("Alan",), ("Grace",)]
    assert people.query("SELECT name FROM people ORDER BY age DESC LIMIT 2 OFFSET 1") == [("Linus",), ("Alan",)]


def test_order_by_alias_and_position(people):
    assert people.query("SELECT name, age * 2 AS dbl FROM people ORDER BY dbl LIMIT 1") == [("Barbara", 60)]
    assert people.query("SELECT name, age FROM people ORDER BY 2 DESC LIMIT 1") == [("Grace", 85)]


def test_null_semantics(people):
    assert people.query("SELECT COUNT(*) FROM people WHERE score > 0") == [(4,)]
    assert people.query("SELECT COUNT(*) FROM people WHERE NOT score > 0") == [(0,)]
    assert people.query("SELECT name FROM people WHERE score IS NULL") == [("Grace",)]
    assert people.query("SELECT NULL = NULL, NULL OR 1, NULL AND 0, 1 IN (2, NULL)") == [(None, 1, 0, None)]
    # NULLs sort first ascending
    assert people.query("SELECT name FROM people ORDER BY score LIMIT 1") == [("Grace",)]


def test_operators(people):
    assert people.query("SELECT name FROM people WHERE name LIKE 'a%' ORDER BY name") == [("Ada",), ("Alan",)]
    assert people.query("SELECT name FROM people WHERE age BETWEEN 35 AND 45 ORDER BY age") == [("Ada",), ("Alan",)]
    assert people.query("SELECT name FROM people WHERE id NOT IN (1,2,3,4)") == [("Barbara",)]
    assert people.query("SELECT 7 / 2, -7 / 2, 7.0 / 2, 7 % 3, 1 / 0, 'a' || 1") == [(3, -3, 3.5, 1, None, "a1")]
    assert people.query("SELECT UPPER(name), LENGTH(city), ABS(-3), COALESCE(score, -1) FROM people WHERE id = 3") \
        == [("GRACE", 8, 3, -1)]


def test_aggregates_and_group_by(people):
    assert people.query("SELECT COUNT(*), COUNT(score), SUM(age), MIN(name), MAX(score) FROM people") \
        == [(5, 4, 246, "Ada", 95.0)]
    rows = people.query("""
        SELECT city, COUNT(*) AS n, AVG(age) FROM people
        GROUP BY city HAVING n > 1 ORDER BY n DESC, city
    """)
    assert rows == [("London", 2, 38.5), ("New York", 2, 57.5)]


def test_aggregate_over_empty_table(db):
    db.execute("CREATE TABLE e (x INTEGER)")
    assert db.query("SELECT COUNT(*), SUM(x), MAX(x) FROM e") == [(0, None, None)]
    assert db.query("SELECT x, COUNT(*) FROM e GROUP BY x") == []


def test_select_without_from_and_rowid(people):
    assert people.query("SELECT 1 + 2 * 3 AS n") == [(7,)]
    assert people.query("SELECT rowid, name FROM people WHERE rowid = 2") == [(2, "Linus")]


def test_schema_errors(people):
    with pytest.raises(SchemaError):
        people.query("SELECT nope FROM people")
    with pytest.raises(SchemaError):
        people.query("SELECT * FROM missing")
    with pytest.raises(SchemaError):
        people.query("SELECT name FROM people WHERE COUNT(*) > 1")
    with pytest.raises(SchemaError):
        people.execute("CREATE TABLE people (x INTEGER)")
    people.execute("CREATE TABLE IF NOT EXISTS people (x INTEGER)")  # no error


# --------------------------------------------------------------------- DML
def test_update_and_delete(people):
    assert people.execute("UPDATE people SET age = age + 1, city = 'Paris' WHERE city = 'London'").rowcount == 2
    assert people.query("SELECT name, age FROM people WHERE city = 'Paris' ORDER BY name") == [("Ada", 37), ("Alan", 42)]
    assert people.execute("DELETE FROM people WHERE age > 50").rowcount == 2
    assert people.query("SELECT COUNT(*) FROM people") == [(3,)]


def test_insert_with_column_list_and_defaults(people):
    people.execute("INSERT INTO people (id, name) VALUES (10, 'Kay')")
    assert people.query("SELECT city, age FROM people WHERE id = 10") == [(None, None)]


def test_parameters(people):
    rows = people.query("SELECT name FROM people WHERE city = ? AND age > ?", ("London", 40))
    assert rows == [("Alan",)]
    people.execute("INSERT INTO people VALUES (?, ?, ?, ?, ?)", (6, "Rob'); DROP TABLE people;--", None, 1, 1.0))
    assert people.query("SELECT COUNT(*) FROM people") == [(6,)]  # injection is just data
    with pytest.raises(PicoDBError):
        people.query("SELECT ? + ?", (1,))


# ------------------------------------------------------------- constraints
def test_primary_key_and_unique(db):
    db.execute("CREATE TABLE u (id INTEGER PRIMARY KEY, email TEXT UNIQUE)")
    db.execute("INSERT INTO u VALUES (1, 'a@x'), (2, NULL), (3, NULL)")  # NULLs don't collide
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO u VALUES (1, 'b@x')")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO u VALUES (4, 'a@x')")
    with pytest.raises(ConstraintError):
        db.execute("UPDATE u SET email = 'a@x' WHERE id = 2")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO u (email) VALUES ('c@x')")  # NULL primary key
    db.execute("UPDATE u SET email = 'a@x' WHERE id = 1")  # same value on same row is fine


def test_type_checking(db):
    db.execute("CREATE TABLE t (i INTEGER, r REAL, s TEXT)")
    db.execute("INSERT INTO t VALUES (2.0, 3, 'x')")
    assert db.query("SELECT i, r FROM t") == [(2, 3.0)]
    for bad in ["(1.5, 1, 'x')", "('1', 1, 'x')", "(1, 'one', 'x')", "(1, 1, 2)"]:
        with pytest.raises(TypeMismatch):
            db.execute(f"INSERT INTO t VALUES {bad}")


def test_multi_row_insert_is_atomic(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (1), (2), (1)")
    assert db.query("SELECT COUNT(*) FROM t") == [(0,)]


def test_unique_index_creation_fails_on_duplicates(db):
    db.execute("CREATE TABLE t (x INTEGER); INSERT INTO t VALUES (1), (1)")
    with pytest.raises(ConstraintError):
        db.execute("CREATE UNIQUE INDEX ux ON t (x)")
    assert "ux" not in db.catalog.indexes


# ------------------------------------------------------------ transactions
def test_transaction_commit_and_rollback(db):
    db.execute("CREATE TABLE t (x INTEGER)")
    db.execute("BEGIN; INSERT INTO t VALUES (1); INSERT INTO t VALUES (2); ROLLBACK")
    assert db.query("SELECT COUNT(*) FROM t") == [(0,)]
    db.execute("BEGIN; INSERT INTO t VALUES (1); COMMIT")
    assert db.query("SELECT COUNT(*) FROM t") == [(1,)]


def test_rollback_undoes_ddl(db):
    db.execute("BEGIN; CREATE TABLE gone (x INTEGER); INSERT INTO gone VALUES (1); ROLLBACK")
    assert db.tables() == []


def test_failed_statement_inside_transaction_keeps_earlier_work(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (2), (1)")
    db.execute("INSERT INTO t VALUES (3)")
    db.execute("COMMIT")
    assert db.query("SELECT id FROM t ORDER BY id") == [(1,), (3,)]


def test_transaction_misuse(db):
    with pytest.raises(TransactionError):
        db.execute("COMMIT")
    db.execute("BEGIN")
    with pytest.raises(TransactionError):
        db.execute("BEGIN")


# ---------------------------------------------------------------- planner
def _plan(db, sql):
    return "\n".join(r[0] for r in db.query("EXPLAIN " + sql))


def test_planner_uses_indexes(people):
    people.execute("CREATE INDEX idx_age ON people (age)")
    assert "IndexScan people USING idx_age (age > 40)" in _plan(people, "SELECT * FROM people WHERE age > 40")
    assert "age >= 30 AND age <= 50" in _plan(people, "SELECT * FROM people WHERE age BETWEEN 30 AND 50")
    assert "age > 30 AND age < 50" in _plan(people, "SELECT * FROM people WHERE 30 < age AND age < 50")
    # unique equality on the primary key wins over a range on age
    assert "__pk_people_id" in _plan(people, "SELECT * FROM people WHERE age > 1 AND id = 3")
    # OR and function calls are not sargable -> full scan
    assert "SeqScan" in _plan(people, "SELECT * FROM people WHERE age = 1 OR id = 2")
    assert "SeqScan" in _plan(people, "SELECT * FROM people WHERE ABS(age) = 30")
    assert "IndexScan" in _plan(people, "DELETE FROM people WHERE id = 1")


def test_index_maintained_through_updates_and_deletes(people):
    people.execute("CREATE INDEX idx_city ON people (city)")
    people.execute("UPDATE people SET city = 'Berlin' WHERE name = 'Ada'")
    people.execute("DELETE FROM people WHERE name = 'Alan'")
    assert people.query("SELECT name FROM people WHERE city = 'London'") == []
    assert people.query("SELECT name FROM people WHERE city = 'Berlin'") == [("Ada",)]


def test_drop_table_and_index(people):
    people.execute("CREATE INDEX i ON people (age)")
    people.execute("DROP INDEX i")
    with pytest.raises(SchemaError):
        people.execute("DROP INDEX __pk_people_id")
    people.execute("DROP TABLE people")
    assert people.tables() == []
    assert people.catalog.indexes == {}


# ------------------------------------------------------------------- joins
@pytest.fixture
def shop(db):
    db.execute("""
        CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, city TEXT);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, amount REAL);
        INSERT INTO customers VALUES (1, 'Asha', 'Bengaluru'), (2, 'Rahul', 'Pune'), (3, 'Meera', 'Bengaluru');
        INSERT INTO orders VALUES (1, 1, 10.0), (2, 1, 20.0), (3, 2, 5.0), (4, 99, 1.0);
    """)
    return db


def test_inner_join(shop):
    rows = shop.query("SELECT c.name, o.amount FROM customers c JOIN orders o ON o.customer_id = c.id ORDER BY o.id")
    assert rows == [("Asha", 10.0), ("Asha", 20.0), ("Rahul", 5.0)]


def test_left_join_pads_with_nulls(shop):
    rows = shop.query("""
        SELECT c.name, COUNT(o.id) AS n, SUM(o.amount) FROM customers c
        LEFT JOIN orders o ON o.customer_id = c.id GROUP BY c.name ORDER BY n DESC, c.name
    """)
    assert rows == [("Asha", 2, 30.0), ("Rahul", 1, 5.0), ("Meera", 0, None)]
    # anti-join: customers without orders
    assert shop.query("SELECT c.name FROM customers c LEFT JOIN orders o ON o.customer_id = c.id "
                      "WHERE o.id IS NULL") == [("Meera",)]


def test_cross_join_comma_syntax_and_self_join(shop):
    assert shop.query("SELECT COUNT(*) FROM customers, orders") == [(12,)]
    assert shop.query("SELECT a.name, b.name FROM customers a JOIN customers b "
                      "ON a.city = b.city AND a.id < b.id") == [("Asha", "Meera")]


def test_three_way_join(shop):
    shop.execute("CREATE TABLE cities (name TEXT PRIMARY KEY, state TEXT)")
    shop.execute("INSERT INTO cities VALUES ('Bengaluru', 'KA'), ('Pune', 'MH')")
    rows = shop.query("""
        SELECT ci.state, SUM(o.amount) FROM orders o
        JOIN customers c ON c.id = o.customer_id
        JOIN cities ci ON ci.name = c.city
        GROUP BY ci.state ORDER BY ci.state
    """)
    assert rows == [("KA", 30.0), ("MH", 5.0)]


def test_star_expansion_in_joins(shop):
    res = shop.execute("SELECT c.*, o.amount FROM customers c JOIN orders o ON o.customer_id = c.id WHERE o.id = 3")
    assert res.columns == ["id", "name", "city", "o.amount"]
    assert res.rows == [(2, "Rahul", "Pune", 5.0)]
    assert len(shop.execute("SELECT * FROM customers c JOIN orders o ON o.customer_id = c.id").columns) == 6


def test_join_name_resolution_errors(shop):
    with pytest.raises(SchemaError, match="ambiguous"):
        shop.query("SELECT id FROM customers c JOIN orders o ON o.customer_id = c.id")
    with pytest.raises(SchemaError, match="distinct alias"):
        shop.query("SELECT 1 FROM customers JOIN customers ON 1")
    with pytest.raises(SchemaError):
        shop.query("SELECT x.name FROM customers c")
    with pytest.raises(SchemaError, match="before its table is joined"):
        shop.query("SELECT 1 FROM customers c JOIN orders o ON o.id = z.id JOIN customers z ON 1")
    with pytest.raises(SQLSyntaxError):
        shop.query("SELECT 1 FROM customers c JOIN orders o")  # missing ON


def test_join_strategy_selection(shop):
    def plan(sql):
        return "\n".join(r[0] for r in shop.query("EXPLAIN " + sql))
    q = "SELECT 1 FROM orders o JOIN customers c ON c.id = o.customer_id"
    assert "IndexNestedLoopJoin customers AS c USING __pk_customers_id" in plan(q)
    q = "SELECT 1 FROM customers c JOIN orders o ON o.customer_id = c.id"
    assert "HashJoin orders AS o" in plan(q)
    shop.execute("CREATE INDEX idx_cust ON orders (customer_id)")
    assert "IndexNestedLoopJoin orders AS o USING idx_cust" in plan(q)
    assert "NestedLoopJoin" in plan("SELECT 1 FROM customers c JOIN orders o ON o.amount > c.id")
