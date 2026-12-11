"""Public API: ``Database`` executes SQL against a single file."""

import dataclasses
from dataclasses import dataclass, field

from . import sqlast as ast
from .btree import BTree
from .catalog import Catalog, ColumnInfo, IndexInfo, TableInfo
from .errors import ConstraintError, PicoDBError, SchemaError, TransactionError, TypeMismatch
from .expr import _ROWID_KEY, evaluate, sort_key
from .pager import Pager
from .parser import parse
from .planner import OUT, plan_scan, plan_select


@dataclass
class Result:
    columns: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    rowcount: int = 0
    message: str = ""

    def __iter__(self):
        return iter(self.rows)

    def scalar(self):
        return self.rows[0][0] if self.rows else None


def connect(path: str) -> "Database":
    return Database(path)


class Database:
    def __init__(self, path: str):
        self.pager = Pager(path)
        if self.pager.is_new:
            tree = BTree.create(self.pager)
            self.pager.catalog_root = tree.root
            self.pager.commit()
        self.catalog = Catalog(self.pager)
        self.in_transaction = False
        self._next_rowid: dict[str, int] = {}

    # --------------------------------------------------------------- lifecycle
    def close(self) -> None:
        if self.in_transaction:
            self._rollback()
        self.pager.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ----------------------------------------------------------------- execute
    def execute(self, sql: str, params=()) -> Result:
        """Execute one or more statements; returns the result of the last one."""
        stmts = parse(sql)
        if not stmts:
            return Result(message="(empty statement)")
        if params and len(stmts) > 1:
            raise PicoDBError("parameters are only supported for single statements")
        result = Result()
        for stmt in stmts:
            if params or _has_params(stmt):
                stmt = _bind(stmt, list(params))
            result = self._run(stmt)
        return result

    def query(self, sql: str, params=()) -> list:
        return self.execute(sql, params).rows

    def _run(self, stmt) -> Result:
        if isinstance(stmt, ast.Begin):
            if self.in_transaction:
                raise TransactionError("a transaction is already active")
            self.in_transaction = True
            return Result(message="BEGIN")
        if isinstance(stmt, ast.Commit):
            if not self.in_transaction:
                raise TransactionError("no active transaction")
            self.pager.commit()
            self.in_transaction = False
            return Result(message="COMMIT")
        if isinstance(stmt, ast.Rollback):
            if not self.in_transaction:
                raise TransactionError("no active transaction")
            self._rollback()
            return Result(message="ROLLBACK")

        # Every statement is atomic: on error, undo just this statement's writes.
        self.pager.savepoint()
        try:
            stmt = self._materialize(stmt)
            result = self._dispatch(stmt)
        except BaseException:
            self.pager.restore()
            self._reload_schema()
            raise
        self.pager.release()
        if not self.in_transaction:
            self.pager.commit()
        return result

    def _materialize(self, node):
        """Run each (uncorrelated) subquery once and splice its result in as literals.

        ``x IN (SELECT ...)`` becomes ``x IN (v1, v2, ...)``, a scalar
        ``(SELECT ...)`` becomes its single value (NULL if no rows) and
        ``EXISTS (SELECT ...)`` becomes 1 or 0. Because the result is a plain
        constant, the planner can still use an index for ``col = (SELECT ...)``.
        """
        if isinstance(node, ast.InList) and len(node.items) == 1 and isinstance(node.items[0], ast.Subquery):
            select = node.items[0].select
            if self._outer_refs(select):
                return self._correlated("in", select, "IN", self._materialize(node.operand), node.negated)
            rows = self._subquery_rows(select, "IN")
            return ast.InList(self._materialize(node.operand), [ast.Literal(r[0]) for r in rows], node.negated)
        if isinstance(node, ast.Subquery):
            if self._outer_refs(node.select):
                return self._correlated("scalar", node.select, "a scalar subquery")
            rows = self._subquery_rows(node.select, "a scalar subquery")
            return ast.Literal(rows[0][0] if rows else None)
        if isinstance(node, ast.Exists):
            if self._outer_refs(node.select):
                return self._correlated("exists", node.select, None)
            return ast.Literal(1 if self._subquery_rows(node.select, None) else 0)
        if isinstance(node, ast.Correlated):
            return node
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            changes = {f.name: self._materialize(getattr(node, f.name)) for f in dataclasses.fields(node)}
            return dataclasses.replace(node, **changes)
        if isinstance(node, list):
            return [self._materialize(x) for x in node]
        if isinstance(node, tuple):
            return tuple(self._materialize(x) for x in node)
        return node

    def _outer_refs(self, select: ast.Select) -> dict:
        """Columns in ``select`` that none of its own tables provide: references to the outer query."""
        if not select.table:
            names, aliases = set(), set()
        else:
            sources = [(select.alias or select.table, select.table)] + [(j.alias or j.table, j.table) for j in select.joins]
            aliases = {a for a, _ in sources}
            names = {"rowid"}
            for _, t in sources:
                names.update(self.catalog.table(t).column_names)
        names |= {i.alias for i in select.items if i.alias}
        outer = {}
        for col in _columns_outside_subqueries(select):
            if (col.table is not None and col.table not in aliases) or (col.table is None and col.name not in names):
                outer[col.key] = col
        return outer

    def _correlated(self, kind, select, one_column_for, operand=None, negated=False):
        """Wrap a correlated subquery: re-run it per outer row, cached by the outer values it reads."""
        keys = sorted(self._outer_refs(select))
        cache = {}

        def runner(env):
            try:
                values = tuple(env[k] for k in keys)
            except KeyError as e:
                raise SchemaError(f"no such column: {e.args[0]} (in a subquery)") from None
            hit = cache.get(values)
            if hit is None:
                bound = _substitute_columns(select, dict(zip(keys, values)))
                hit = cache[values] = self._subquery_rows(bound, one_column_for)
            return hit

        return ast.Correlated(kind, select, operand, negated, runner)

    def _subquery_rows(self, select: ast.Select, one_column_for) -> list:
        res = self._select(self._materialize(select))
        if one_column_for and len(res.columns) != 1:
            raise SchemaError(f"{one_column_for} must select exactly one column, not {len(res.columns)}")
        return res.rows

    def _rollback(self) -> None:
        self.pager.rollback()
        self._reload_schema()
        self.in_transaction = False

    def _reload_schema(self) -> None:
        self.catalog.load()
        self._next_rowid.clear()

    def _dispatch(self, stmt) -> Result:
        handler = {
            ast.Select: self._select,
            ast.Insert: self._insert,
            ast.Update: self._update,
            ast.Delete: self._delete,
            ast.CreateTable: self._create_table,
            ast.CreateIndex: self._create_index,
            ast.DropTable: self._drop_table,
            ast.DropIndex: self._drop_index,
            ast.Explain: self._explain,
        }.get(type(stmt))
        if handler is None:
            raise PicoDBError(f"unsupported statement {type(stmt).__name__}")
        return handler(stmt)

    # ------------------------------------------------------------------ queries
    def _select(self, stmt: ast.Select) -> Result:
        plan, columns = plan_select(self.pager, self.catalog, stmt)
        rows = [env[OUT] for env in plan.rows()]
        return Result(columns, rows, len(rows))

    def _explain(self, stmt: ast.Explain) -> Result:
        inner = stmt.statement
        if isinstance(inner, ast.Select):
            plan, _ = plan_select(self.pager, self.catalog, inner)
        elif isinstance(inner, (ast.Update, ast.Delete)):
            table = self.catalog.table(inner.table)
            plan = plan_scan(self.pager, self.catalog, table, inner.where)
        else:
            raise PicoDBError("EXPLAIN supports SELECT, UPDATE and DELETE")
        lines = list(plan.explain())
        return Result(["plan"], [(line,) for line in lines], len(lines))

    # -------------------------------------------------------------------- DML
    def _insert(self, stmt: ast.Insert) -> Result:
        table = self.catalog.table(stmt.table)
        cols = stmt.columns or table.column_names
        if len(set(cols)) != len(cols):
            raise SchemaError("duplicate column in INSERT column list")
        for c in cols:
            table.position(c)
        tree = BTree(self.pager, table.root)
        indexes = self.catalog.indexes_on(table.name)

        for exprs in stmt.rows:
            if len(exprs) != len(cols):
                raise SchemaError(f"{len(cols)} columns but {len(exprs)} values supplied")
            given = {c: evaluate(e, {}) for c, e in zip(cols, exprs)}
            values = [_coerce(given.get(c.name), c, table.name) for c in table.columns]
            rowid = self._allocate_rowid(table, tree)
            for ix in indexes:
                self._check_unique(ix, values[table.position(ix.column)], rowid)
            tree.insert(rowid, values)
            self.catalog.adjust_row_count(table.name, 1)
            for ix in indexes:
                BTree(self.pager, ix.root).insert(
                    (sort_key(values[table.position(ix.column)]), rowid), None)
        n = len(stmt.rows)
        return Result(rowcount=n, message=f"INSERT {n}")

    def _update(self, stmt: ast.Update) -> Result:
        table = self.catalog.table(stmt.table)
        assigns = [(table.position(c), table.column(c), e) for c, e in stmt.assignments]
        if len({p for p, _, _ in assigns}) != len(assigns):
            raise SchemaError("column assigned more than once")
        targets = list(plan_scan(self.pager, self.catalog, table, stmt.where).rows())
        tree = BTree(self.pager, table.root)
        indexes = self.catalog.indexes_on(table.name)

        for env in targets:
            rowid = env[_ROWID_KEY]
            old = [env[c] for c in table.column_names]
            new = list(old)
            for pos, col, e in assigns:
                new[pos] = _coerce(evaluate(e, env), col, table.name)
            for ix in indexes:
                p = table.position(ix.column)
                if sort_key(old[p]) != sort_key(new[p]):
                    self._check_unique(ix, new[p], rowid)
                    itree = BTree(self.pager, ix.root)
                    itree.delete((sort_key(old[p]), rowid))
                    itree.insert((sort_key(new[p]), rowid), None)
            tree.insert(rowid, new, replace=True)
        return Result(rowcount=len(targets), message=f"UPDATE {len(targets)}")

    def _delete(self, stmt: ast.Delete) -> Result:
        table = self.catalog.table(stmt.table)
        targets = list(plan_scan(self.pager, self.catalog, table, stmt.where).rows())
        tree = BTree(self.pager, table.root)
        indexes = self.catalog.indexes_on(table.name)
        for env in targets:
            rowid = env[_ROWID_KEY]
            for ix in indexes:
                BTree(self.pager, ix.root).delete((sort_key(env[ix.column]), rowid))
            tree.delete(rowid)
        self.catalog.adjust_row_count(table.name, -len(targets))
        return Result(rowcount=len(targets), message=f"DELETE {len(targets)}")

    def _allocate_rowid(self, table: TableInfo, tree: BTree) -> int:
        nxt = self._next_rowid.get(table.name)
        if nxt is None:
            nxt = (tree.max_key(default=0) or 0) + 1
        self._next_rowid[table.name] = nxt + 1
        return nxt

    def _check_unique(self, ix: IndexInfo, value, rowid: int) -> None:
        if not ix.unique or value is None:
            return
        k = sort_key(value)
        for (key, other), _ in BTree(self.pager, ix.root).scan((k,)):
            if key != k:
                break
            if other != rowid:
                raise ConstraintError(f"UNIQUE constraint failed: {ix.table}.{ix.column} = {value!r}")

    # -------------------------------------------------------------------- DDL
    def _create_table(self, stmt: ast.CreateTable) -> Result:
        if stmt.name in self.catalog.tables:
            if stmt.if_not_exists:
                return Result(message="CREATE TABLE (exists)")
            raise SchemaError(f"table {stmt.name} already exists")
        names = [c.name for c in stmt.columns]
        if len(set(names)) != len(names):
            raise SchemaError("duplicate column name")
        if sum(c.primary_key for c in stmt.columns) > 1:
            raise SchemaError("a table can have only one PRIMARY KEY column")
        if "rowid" in names:
            raise SchemaError("'rowid' is reserved")

        tree = BTree.create(self.pager)
        cols = [ColumnInfo(c.name, c.type, c.primary_key, c.not_null, c.unique) for c in stmt.columns]
        table = TableInfo(stmt.name, tree.root, cols)
        self.catalog.add_table(table)
        for c in cols:
            if c.unique:
                kind = "pk" if c.primary_key else "unique"
                ix = IndexInfo(f"__{kind}_{table.name}_{c.name}", table.name, c.name,
                               BTree.create(self.pager).root, True, auto=True)
                self.catalog.add_index(ix)
        return Result(message="CREATE TABLE")

    def _create_index(self, stmt: ast.CreateIndex) -> Result:
        if stmt.name in self.catalog.indexes:
            if stmt.if_not_exists:
                return Result(message="CREATE INDEX (exists)")
            raise SchemaError(f"index {stmt.name} already exists")
        table = self.catalog.table(stmt.table)
        pos = table.position(stmt.column)
        itree = BTree.create(self.pager)
        ix = IndexInfo(stmt.name, table.name, stmt.column, itree.root, stmt.unique)
        seen = set()
        for rowid, values in BTree(self.pager, table.root).scan():  # backfill
            k = sort_key(values[pos])
            if ix.unique and values[pos] is not None:
                if k in seen:
                    raise ConstraintError(f"cannot create UNIQUE index: duplicate value {values[pos]!r}")
                seen.add(k)
            itree.insert((k, rowid), None)
        self.catalog.add_index(ix)
        return Result(message="CREATE INDEX")

    def _drop_table(self, stmt: ast.DropTable) -> Result:
        if stmt.name not in self.catalog.tables:
            if stmt.if_exists:
                return Result(message="DROP TABLE (absent)")
            raise SchemaError(f"no such table: {stmt.name}")
        self.catalog.drop_table(stmt.name)
        self._next_rowid.pop(stmt.name, None)
        return Result(message="DROP TABLE")

    def _drop_index(self, stmt: ast.DropIndex) -> Result:
        ix = self.catalog.indexes.get(stmt.name)
        if ix is None:
            if stmt.if_exists:
                return Result(message="DROP INDEX (absent)")
            raise SchemaError(f"no such index: {stmt.name}")
        if ix.auto:
            raise SchemaError("cannot drop an index that enforces PRIMARY KEY/UNIQUE")
        self.catalog.drop_index(stmt.name)
        return Result(message="DROP INDEX")

    # -------------------------------------------------------------- introspection
    def tables(self) -> list:
        return sorted(self.catalog.tables)

    def schema(self, table: str = None) -> list:
        out = []
        for name in ([table] if table else self.tables()):
            t = self.catalog.table(name)
            out.append(t.to_sql() + ";")
            for ix in sorted(self.catalog.indexes_on(name), key=lambda i: i.name):
                if not ix.auto:
                    out.append(ix.to_sql() + ";")
        return out


# ------------------------------------------------------------------- helpers
def _coerce(value, col: ColumnInfo, table: str):
    if value is None:
        if col.not_null:
            what = "PRIMARY KEY" if col.primary_key else "NOT NULL"
            raise ConstraintError(f"{what} constraint failed: {table}.{col.name}")
        return None
    if col.type == "INTEGER":
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
    elif col.type == "REAL":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif col.type == "TEXT":
        if isinstance(value, str):
            return value
    raise TypeMismatch(f"{table}.{col.name} is {col.type}, cannot store {type(value).__name__} {value!r}")


def _columns_outside_subqueries(node):
    """Yield the Column nodes of a statement, without entering nested subqueries."""
    if isinstance(node, ast.Column):
        yield node
    elif isinstance(node, (ast.Subquery, ast.Exists, ast.Correlated)):
        return
    elif dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            yield from _columns_outside_subqueries(getattr(node, f.name))
    elif isinstance(node, (list, tuple)):
        for x in node:
            yield from _columns_outside_subqueries(x)


def _substitute_columns(node, values: dict):
    """Copy of ``node`` with each Column whose key is in ``values`` replaced by a Literal."""
    if isinstance(node, ast.Column):
        return ast.Literal(values[node.key]) if node.key in values else node
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        return dataclasses.replace(node, **{f.name: _substitute_columns(getattr(node, f.name), values)
                                            for f in dataclasses.fields(node)})
    if isinstance(node, list):
        return [_substitute_columns(x, values) for x in node]
    if isinstance(node, tuple):
        return tuple(_substitute_columns(x, values) for x in node)
    return node


def _has_params(node) -> bool:
    if isinstance(node, ast.Param):
        return True
    if dataclasses.is_dataclass(node):
        return any(_has_params(getattr(node, f.name)) for f in dataclasses.fields(node))
    if isinstance(node, (list, tuple)):
        return any(_has_params(x) for x in node)
    return False


def _bind(stmt, params: list):
    used = set()

    def sub(node):
        if isinstance(node, ast.Param):
            if node.index >= len(params):
                raise PicoDBError(f"missing value for parameter #{node.index + 1}")
            used.add(node.index)
            return ast.Literal(params[node.index])
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            changes = {f.name: sub(getattr(node, f.name)) for f in dataclasses.fields(node)}
            return dataclasses.replace(node, **changes)
        if isinstance(node, list):
            return [sub(x) for x in node]
        if isinstance(node, tuple):
            return tuple(sub(x) for x in node)
        return node

    bound = sub(stmt)
    if len(used) != len(params):
        raise PicoDBError(f"expected {len(used)} parameters, got {len(params)}")
    return bound
