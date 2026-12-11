"""Query planner and Volcano-style (iterator) executor.

A SELECT becomes a tree of operators, each a generator of row environments:

    Limit -> Sort -> Project -> [Filter(HAVING)] -> [Aggregate] -> Filter(WHERE) -> Scan

The planner's main job is choosing the access path: a full ``SeqScan`` or an
``IndexScan`` driven by a sargable predicate in the WHERE clause
(``col = c``, ``col < c``, ``col BETWEEN a AND b`` ...). The full WHERE clause
is always re-applied on top of an index scan, so the index only has to return
a superset of the matching rows — that keeps the planner simple and safe.
"""

from itertools import islice

from . import sqlast as ast
from .btree import BTree
from .errors import SchemaError
from .expr import (ROWID, Accumulator, _AGG_KEY, _ROWID_KEY, aggregates_in,
                   columns_in, evaluate, is_constant, sort_key, truthy)

_FLIP = {"=": "=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}
_SMALLEST_NON_NULL = ((1, float("-inf")),)
OUT = "__out__"


def row_env(table, rowid, values) -> dict:
    env = dict(zip(table.column_names, values))
    env[_ROWID_KEY] = rowid
    return env


# --------------------------------------------------------------------- operators
class Operator:
    children: tuple = ()

    def describe(self) -> str:
        raise NotImplementedError

    def explain(self, depth: int = 0):
        yield "  " * depth + ("-> " if depth else "") + self.describe()
        for c in self.children:
            yield from c.explain(depth + 1)


class SingleRow(Operator):
    def describe(self):
        return "SingleRow"

    def rows(self):
        yield {}


class SeqScan(Operator):
    def __init__(self, pager, table):
        self.pager, self.table = pager, table

    def describe(self):
        return f"SeqScan {self.table.name}"

    def rows(self):
        for rowid, values in BTree(self.pager, self.table.root).scan():
            yield row_env(self.table, rowid, values)


class IndexScan(Operator):
    """Range scan over an index whose keys are (sort_key(value), rowid)."""

    def __init__(self, pager, table, index, lo, lo_inc, hi, hi_inc, has_lo, has_hi):
        self.pager, self.table, self.index = pager, table, index
        self.lo, self.lo_inc, self.hi, self.hi_inc = lo, lo_inc, hi, hi_inc
        self.has_lo, self.has_hi = has_lo, has_hi

    def describe(self):
        c = self.index.column
        if self.has_lo and self.has_hi and self.lo_inc and self.hi_inc and sort_key(self.lo) == sort_key(self.hi):
            cond = f"{c} = {ast.Literal(self.lo).to_sql()}"
        else:
            parts = []
            if self.has_lo:
                parts.append(f"{c} {'>=' if self.lo_inc else '>'} {ast.Literal(self.lo).to_sql()}")
            if self.has_hi:
                parts.append(f"{c} {'<=' if self.hi_inc else '<'} {ast.Literal(self.hi).to_sql()}")
            cond = " AND ".join(parts)
        return f"IndexScan {self.table.name} USING {self.index.name} ({cond})"

    def rows(self):
        table_tree = BTree(self.pager, self.table.root)
        index_tree = BTree(self.pager, self.index.root)
        lo_key = sort_key(self.lo) if self.has_lo else None
        hi_key = sort_key(self.hi) if self.has_hi else None
        start = (lo_key,) if self.has_lo else _SMALLEST_NON_NULL
        for (k, rowid), _ in index_tree.scan(start):
            if self.has_lo and not self.lo_inc and k == lo_key:
                continue
            if self.has_hi and (k > hi_key or (k == hi_key and not self.hi_inc)):
                return
            yield row_env(self.table, rowid, table_tree.get(rowid))


class Filter(Operator):
    def __init__(self, child, predicate, label="Filter"):
        self.children = (child,)
        self.predicate, self.label = predicate, label

    def describe(self):
        return f"{self.label} ({self.predicate.to_sql()})"

    def rows(self):
        pred = self.predicate
        for env in self.children[0].rows():
            if truthy(evaluate(pred, env)):
                yield env


class Aggregate(Operator):
    def __init__(self, child, group_by, calls, column_names):
        self.children = (child,)
        self.group_by, self.calls, self.column_names = group_by, calls, column_names

    def describe(self):
        fns = ", ".join(c.to_sql() for c in self.calls) or "-"
        if self.group_by:
            return f"HashAggregate BY ({', '.join(g.to_sql() for g in self.group_by)}) [{fns}]"
        return f"Aggregate [{fns}]"

    def rows(self):
        groups: dict = {}
        for env in self.children[0].rows():
            key = tuple(sort_key(evaluate(g, env)) for g in self.group_by)
            entry = groups.get(key)
            if entry is None:
                entry = groups[key] = (env, [Accumulator(c) for c in self.calls])
            for acc in entry[1]:
                acc.add(env)
        if not groups and not self.group_by:  # aggregate over empty input -> one row
            empty = dict.fromkeys(self.column_names)
            groups[()] = (empty, [Accumulator(c) for c in self.calls])
        for first, accs in groups.values():
            out = dict(first)
            out[_AGG_KEY] = {id(a.call): a.result() for a in accs}
            yield out


class Project(Operator):
    def __init__(self, child, items, table):
        self.children = (child,)
        self.items, self.table = items, table

    def describe(self):
        return "Project (" + ", ".join(
            "*" if i.expr is None else i.expr.to_sql() + (f" AS {i.alias}" if i.alias else "")
            for i in self.items) + ")"

    def rows(self):
        for env in self.children[0].rows():
            out = []
            for item in self.items:
                if item.expr is None:
                    out.extend(env[c] for c in self.table.column_names)
                else:
                    v = evaluate(item.expr, env)
                    out.append(v)
                    if item.alias:
                        env[item.alias] = v
            env[OUT] = tuple(out)
            yield env


class Sort(Operator):
    def __init__(self, child, order_by, n_out):
        self.children = (child,)
        self.order_by, self.n_out = order_by, n_out

    def describe(self):
        return "Sort (" + ", ".join(o.expr.to_sql() + (" DESC" if o.desc else "") for o in self.order_by) + ")"

    def _getter(self, expr):
        if isinstance(expr, ast.Literal) and isinstance(expr.value, int):
            pos = expr.value
            if not 1 <= pos <= self.n_out:
                raise SchemaError(f"ORDER BY position {pos} is out of range")
            return lambda env: env[OUT][pos - 1]
        return lambda env: evaluate(expr, env)

    def rows(self):
        rows = list(self.children[0].rows())
        for item in reversed(self.order_by):  # stable multi-key sort
            get = self._getter(item.expr)
            rows.sort(key=lambda env: sort_key(get(env)), reverse=item.desc)
        return iter(rows)


class Limit(Operator):
    def __init__(self, child, limit, offset):
        self.children = (child,)
        self.limit, self.offset = limit, offset

    def describe(self):
        s = f"Limit {self.limit if self.limit is not None else 'ALL'}"
        return s + (f" OFFSET {self.offset}" if self.offset else "")

    def rows(self):
        stop = None if self.limit is None else self.offset + self.limit
        return islice(self.children[0].rows(), self.offset, stop)


# ----------------------------------------------------------------------- planner
def split_conjuncts(e) -> list:
    if isinstance(e, ast.Binary) and e.op == "AND":
        return split_conjuncts(e.left) + split_conjuncts(e.right)
    return [e]


def _sargable(conj):
    """Return (column, [(op, value), ...]) if the predicate can drive an index."""
    if isinstance(conj, ast.Binary) and conj.op in _FLIP:
        if isinstance(conj.left, ast.Column) and is_constant(conj.right):
            return conj.left.name, [(conj.op, evaluate(conj.right, {}))]
        if isinstance(conj.right, ast.Column) and is_constant(conj.left):
            return conj.right.name, [(_FLIP[conj.op], evaluate(conj.left, {}))]
    if (isinstance(conj, ast.Between) and not conj.negated and isinstance(conj.operand, ast.Column)
            and is_constant(conj.low) and is_constant(conj.high)):
        return conj.operand.name, [(">=", evaluate(conj.low, {})), ("<=", evaluate(conj.high, {}))]
    return None


def choose_access_path(pager, catalog, table, where):
    """Pick the cheapest scan: unique-equality > equality > range > full scan."""
    if where is None:
        return SeqScan(pager, table)
    indexed = {ix.column: ix for ix in catalog.indexes_on(table.name)}
    bounds: dict = {}
    for conj in split_conjuncts(where):
        found = _sargable(conj)
        if found and found[0] in indexed and all(v is not None for _, v in found[1]):
            bounds.setdefault(found[0], []).extend(found[1])
    if not bounds:
        return SeqScan(pager, table)

    def rank(col):
        has_eq = any(op == "=" for op, _ in bounds[col])
        return (has_eq and indexed[col].unique, has_eq, len(bounds[col]))

    col = max(bounds, key=rank)
    lo = hi = None
    has_lo = has_hi = False
    lo_inc = hi_inc = True
    for op, v in bounds[col]:
        k = sort_key(v)
        if op in ("=", ">", ">="):
            inc = op != ">"
            if not has_lo or k > sort_key(lo) or (k == sort_key(lo) and not inc):
                lo, lo_inc, has_lo = v, inc, True
        if op in ("=", "<", "<="):
            inc = op != "<"
            if not has_hi or k < sort_key(hi) or (k == sort_key(hi) and not inc):
                hi, hi_inc, has_hi = v, inc, True
    return IndexScan(pager, table, indexed[col], lo, lo_inc, hi, hi_inc, has_lo, has_hi)


def _check_columns(exprs, allowed, where_clause):
    for e in exprs:
        if e is None:
            continue
        for name in columns_in(e):
            if name not in allowed:
                raise SchemaError(f"no such column: {name} (in {where_clause})")


def _const_int(e, what):
    if e is None:
        return None
    if not is_constant(e):
        raise SchemaError(f"{what} must be a constant")
    v = evaluate(e, {})
    if not isinstance(v, int) or v < 0:
        raise SchemaError(f"{what} must be a non-negative integer")
    return v


def plan_select(pager, catalog, stmt: ast.Select):
    table = catalog.table(stmt.table) if stmt.table else None
    base_cols = set(table.column_names) | {ROWID} if table else set()

    item_exprs = [i.expr for i in stmt.items if i.expr is not None]
    if table is None and len(item_exprs) != len(stmt.items):
        raise SchemaError("SELECT * requires a FROM clause")
    aliases = {i.alias for i in stmt.items if i.alias}

    _check_columns([stmt.where] + stmt.group_by + item_exprs, base_cols, "SELECT")
    _check_columns([stmt.having] + [o.expr for o in stmt.order_by], base_cols | aliases, "HAVING/ORDER BY")
    if stmt.where is not None and aggregates_in(stmt.where):
        raise SchemaError("aggregate functions are not allowed in WHERE")
    for g in stmt.group_by:
        if aggregates_in(g):
            raise SchemaError("aggregate functions are not allowed in GROUP BY")

    if table is None:
        node = SingleRow()
        if stmt.where is not None:
            node = Filter(node, stmt.where)
    else:
        node = choose_access_path(pager, catalog, table, stmt.where)
        if stmt.where is not None:
            node = Filter(node, stmt.where)

    calls = []
    for e in item_exprs + ([stmt.having] if stmt.having else []) + [o.expr for o in stmt.order_by]:
        calls.extend(aggregates_in(e))
    if calls or stmt.group_by:
        node = Aggregate(node, stmt.group_by, calls, table.column_names if table else [])
    elif stmt.having is not None:
        raise SchemaError("HAVING requires GROUP BY or an aggregate")

    node = Project(node, stmt.items, table)
    if stmt.having is not None:  # after Project so HAVING may use SELECT aliases
        node = Filter(node, stmt.having, label="Having")
    n_out = sum(len(table.column_names) if i.expr is None else 1 for i in stmt.items)
    if stmt.order_by:
        node = Sort(node, stmt.order_by, n_out)
    limit, offset = _const_int(stmt.limit, "LIMIT"), _const_int(stmt.offset, "OFFSET")
    if limit is not None or offset:
        node = Limit(node, limit, offset or 0)

    columns = []
    for item in stmt.items:
        if item.expr is None:
            columns.extend(table.column_names)
        else:
            columns.append(item.alias or item.expr.to_sql())
    return node, columns


def plan_scan(pager, catalog, table, where):
    """Access path + filter, used by UPDATE and DELETE to find target rows."""
    _check_columns([where], set(table.column_names) | {ROWID}, "WHERE")
    if where is not None and aggregates_in(where):
        raise SchemaError("aggregate functions are not allowed in WHERE")
    node = choose_access_path(pager, catalog, table, where)
    return Filter(node, where) if where is not None else node
