"""Query planner and Volcano-style (iterator) executor.

A SELECT becomes a tree of operators, each a generator of row environments:

    Limit -> Sort -> [Having] -> Project -> [Aggregate] -> Filter(WHERE) -> Joins -> Scan

Joins form a left-deep tree. For each joined table the planner picks
IndexNestedLoopJoin, HashJoin or NestedLoopJoin, and supports INNER, LEFT and
CROSS. When an equality join could use an index, a small cost model decides
between the index and a hash table, from the estimated number of outer rows,
the inner table's size and the B+trees' heights (see "Cost model" below).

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
                   column_refs, evaluate, is_constant, sort_key, truthy)

_FLIP = {"=": "=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}

# Cost model. Units are roughly microseconds, fitted from bench/join_crossover.py:
# an index join costs one B+tree descent (index, then table) per outer row; a hash
# join reads the whole inner table once to build a hash table, then probes it.
COST_PER_TREE_LEVEL = 1.5      # one level of an index or table lookup
COST_HASH_BUILD_ROW = 1.46     # scan one inner row and add it to the hash table
COST_HASH_PROBE_ROW = 3.5      # look up one outer row in the hash table
EQ_SELECTIVITY = 0.1           # rows matching "col = x" on a non-unique index, without statistics
RANGE_SELECTIVITY = 1 / 3      # rows matching a range we can't interpolate (text, open bounds)
_SMALLEST_NON_NULL = ((1, float("-inf")),)
OUT = "__out__"


def row_env(table, rowid, values, alias=None) -> dict:
    """Row environment: each column under its bare and qualified name."""
    env = dict(zip(table.column_names, values))
    alias = alias or table.name
    for name, v in zip(table.column_names, values):
        env[f"{alias}.{name}"] = v
    env[_ROWID_KEY] = rowid
    env[f"{alias}.{ROWID}"] = rowid
    return env


def null_env(table, alias) -> dict:
    """All-NULL row used to pad the right side of an unmatched LEFT JOIN."""
    return row_env(table, None, [None] * len(table.columns), alias)


class Scope:
    """Name resolution for the tables in a FROM clause."""

    def __init__(self, sources):
        self.sources = sources                       # [(alias, TableInfo)]
        self.by_alias = dict(sources)
        self.owners: dict = {}
        for alias, t in sources:
            for c in t.column_names + [ROWID]:
                self.owners.setdefault(c, []).append(alias)

    def owner(self, col: ast.Column) -> str:
        if col.table is not None:
            t = self.by_alias.get(col.table)
            if t is None:
                raise SchemaError(f"no such table or alias: {col.table}")
            if not (t.has(col.name) or col.name == ROWID):
                raise SchemaError(f"no such column: {col.key}")
            return col.table
        owners = self.owners.get(col.name)
        if not owners:
            raise SchemaError(f"no such column: {col.name}")
        if len(owners) > 1:
            raise SchemaError(f"ambiguous column name: {col.name} (qualify it, e.g. {owners[0]}.{col.name})")
        return owners[0]

    def check(self, exprs, extra_names=frozenset()) -> None:
        for e in exprs:
            if e is None:
                continue
            for c in column_refs(e):
                if c.table is None and c.name in extra_names:
                    continue
                self.owner(c)

    def owned_by(self, alias):
        return lambda col: self.owner(col) == alias


# --------------------------------------------------------------------- operators
class Operator:
    children: tuple = ()

    def describe(self) -> str:
        raise NotImplementedError

    def explain(self, depth: int = 0):
        yield "  " * depth + ("-> " if depth else "") + self.describe()
        for c in self.children:
            yield from c.explain(depth + 1)


def _name(table, alias):
    return table.name if alias in (None, table.name) else f"{table.name} AS {alias}"


class SingleRow(Operator):
    def describe(self):
        return "SingleRow"

    def rows(self):
        yield {}


class SeqScan(Operator):
    def __init__(self, pager, table, alias=None, est_rows=None):
        self.pager, self.table, self.alias = pager, table, alias or table.name
        self.est_rows = est_rows

    def describe(self):
        return f"SeqScan {_name(self.table, self.alias)}"

    def rows(self):
        for rowid, values in BTree(self.pager, self.table.root).scan():
            yield row_env(self.table, rowid, values, self.alias)


class IndexScan(Operator):
    """Range scan over an index whose keys are (sort_key(value), rowid)."""

    def __init__(self, pager, table, index, lo, lo_inc, hi, hi_inc, has_lo, has_hi, alias=None, est_rows=None):
        self.pager, self.table, self.index = pager, table, index
        self.lo, self.lo_inc, self.hi, self.hi_inc = lo, lo_inc, hi, hi_inc
        self.has_lo, self.has_hi = has_lo, has_hi
        self.alias = alias or table.name
        self.est_rows = est_rows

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
        return f"IndexScan {_name(self.table, self.alias)} USING {self.index.name} ({cond})"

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
            yield row_env(self.table, rowid, table_tree.get(rowid), self.alias)


class _Join(Operator):
    """Base for joins: left child is the outer input, right side is a base table.

    Subclasses only decide which right-hand rows are *candidates* for a given
    left row; the full ON condition is always re-checked, and LEFT JOIN
    padding is handled here once for all strategies.
    """

    strategy = "Join"

    def __init__(self, left, pager, table, alias, on, kind):
        self.children = (left,)
        self.pager, self.table, self.alias, self.on, self.kind = pager, table, alias, on, kind
        self.est_rows = None
        self.costs = None  # (index cost, hash cost) when both strategies were possible

    def cost_note(self) -> str:
        if not self.costs:
            return ""
        idx, hsh = self.costs
        outer = self.children[0].est_rows
        rows = f"est. {outer:,} outer row{'' if outer == 1 else 's'}"
        if isinstance(self, HashJoin):
            return f" [{rows}: hash cost {hsh:,.0f} beats index {idx:,.0f}]"
        return f" [{rows}: index cost {idx:,.0f} beats hash {hsh:,.0f}]"

    def detail(self) -> str:
        return f" ON {self.on.to_sql()}" if self.on is not None else ""

    def describe(self):
        kind = "" if self.kind == "INNER" else f" {self.kind}"
        return f"{self.strategy}{kind} {_name(self.table, self.alias)}{self.detail()}"

    def candidates(self, left_env):
        raise NotImplementedError

    def rows(self):
        on = self.on
        for lenv in self.children[0].rows():
            matched = False
            for renv in self.candidates(lenv):
                env = {**lenv, **renv}
                if on is None or truthy(evaluate(on, env)):
                    matched = True
                    yield env
            if not matched and self.kind == "LEFT":
                yield {**lenv, **null_env(self.table, self.alias)}


class NestedLoopJoin(_Join):
    strategy = "NestedLoopJoin"

    def candidates(self, left_env):
        if not hasattr(self, "_inner"):
            self._inner = list(SeqScan(self.pager, self.table, self.alias).rows())
        return self._inner


class HashJoin(_Join):
    """Equi-join without an index: hash the right table once, probe per left row."""

    strategy = "HashJoin"

    def __init__(self, left, pager, table, alias, on, kind, right_col, left_expr):
        super().__init__(left, pager, table, alias, on, kind)
        self.right_col, self.left_expr = right_col, left_expr

    def detail(self):
        return f" ON {self.on.to_sql()}" + (self.cost_note() or f" [hash on {self.right_col}]")

    def candidates(self, left_env):
        if not hasattr(self, "_buckets"):
            self._buckets = {}
            for env in SeqScan(self.pager, self.table, self.alias).rows():
                v = env[self.right_col]
                if v is not None:
                    self._buckets.setdefault(sort_key(v), []).append(env)
        v = evaluate(self.left_expr, left_env)
        return () if v is None else self._buckets.get(sort_key(v), ())


class IndexNestedLoopJoin(_Join):
    """Equi-join where the right column is indexed: one B+tree probe per left row."""

    strategy = "IndexNestedLoopJoin"

    def __init__(self, left, pager, table, alias, on, kind, index, left_expr):
        super().__init__(left, pager, table, alias, on, kind)
        self.index, self.left_expr = index, left_expr

    def detail(self):
        return f" USING {self.index.name} ON {self.on.to_sql()}{self.cost_note()}"

    def candidates(self, left_env):
        v = evaluate(self.left_expr, left_env)
        if v is None:
            return
        k = sort_key(v)
        table_tree = BTree(self.pager, self.table.root)
        for (key, rowid), _ in BTree(self.pager, self.index.root).scan((k,)):
            if key != k:
                return
            yield row_env(self.table, rowid, table_tree.get(rowid), self.alias)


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
    def __init__(self, child, group_by, calls, empty_env):
        self.children = (child,)
        self.group_by, self.calls, self.empty_env = group_by, calls, empty_env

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
            groups[()] = (dict(self.empty_env), [Accumulator(c) for c in self.calls])
        for first, accs in groups.values():
            out = dict(first)
            out[_AGG_KEY] = {id(a.call): a.result() for a in accs}
            yield out


class Project(Operator):
    """items: list of ("keys", [env keys]) for * / t.*, or ("expr", expr, alias)."""

    def __init__(self, child, items):
        self.children = (child,)
        self.items = items

    def describe(self):
        parts = []
        for item in self.items:
            if item[0] == "keys":
                parts.append(item[2])
            else:
                parts.append(item[1].to_sql() + (f" AS {item[2]}" if item[2] else ""))
        return "Project (" + ", ".join(parts) + ")"

    def rows(self):
        for env in self.children[0].rows():
            out = []
            for item in self.items:
                if item[0] == "keys":
                    out.extend(env[k] for k in item[1])
                else:
                    v = evaluate(item[1], env)
                    out.append(v)
                    if item[2]:
                        env[item[2]] = v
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


def _sargable(conj, owns):
    """Return (column, [(op, value), ...]) if the predicate can drive an index."""
    def col(e):
        return isinstance(e, ast.Column) and owns(e)

    if isinstance(conj, ast.Binary) and conj.op in _FLIP:
        if col(conj.left) and is_constant(conj.right):
            return conj.left.name, [(conj.op, evaluate(conj.right, {}))]
        if col(conj.right) and is_constant(conj.left):
            return conj.right.name, [(_FLIP[conj.op], evaluate(conj.left, {}))]
    if (isinstance(conj, ast.Between) and not conj.negated and col(conj.operand)
            and is_constant(conj.low) and is_constant(conj.high)):
        return conj.operand.name, [(">=", evaluate(conj.low, {})), ("<=", evaluate(conj.high, {}))]
    return None


def choose_access_path(pager, catalog, table, where, owns, alias=None):
    """Pick the cheapest scan: unique-equality > equality > range > full scan."""
    n = catalog.row_count(table.name)
    if where is None:
        return SeqScan(pager, table, alias, est_rows=n)
    indexed = {ix.column: ix for ix in catalog.indexes_on(table.name)}
    bounds: dict = {}
    for conj in split_conjuncts(where):
        found = _sargable(conj, owns)
        if found and found[0] in indexed and all(v is not None for _, v in found[1]):
            bounds.setdefault(found[0], []).extend(found[1])
    if not bounds:
        return SeqScan(pager, table, alias, est_rows=n)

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
    index = indexed[col]
    if has_lo and has_hi and sort_key(lo) == sort_key(hi):
        est = 1 if index.unique else max(1, round(n * EQ_SELECTIVITY))
    else:
        est = max(1, round(n * _range_fraction(pager, index, lo if has_lo else None, hi if has_hi else None)))
    return IndexScan(pager, table, index, lo, lo_inc, hi, hi_inc, has_lo, has_hi, alias, est_rows=min(est, n))


def _range_fraction(pager, index, lo, hi) -> float:
    """Share of rows in [lo, hi], assuming numbers spread evenly between the index's min and max."""
    tree = BTree(pager, index.root)
    first = next(iter(tree.scan(_SMALLEST_NON_NULL)), None)
    last = tree.max_key()
    if first is None or last is None or first[0][0][0] != 1 or last[0][0] != 1:
        return RANGE_SELECTIVITY  # empty, or not numeric: no basis for interpolation
    lo_k, hi_k = sort_key(lo) if lo is not None else None, sort_key(hi) if hi is not None else None
    if (lo_k and lo_k[0] != 1) or (hi_k and hi_k[0] != 1):
        return RANGE_SELECTIVITY
    vmin, vmax = first[0][0][1], last[0][1]
    if vmax <= vmin:
        return 1.0
    a = max(vmin, lo_k[1]) if lo_k else vmin
    b = min(vmax, hi_k[1]) if hi_k else vmax
    return max(0.0, min(1.0, (b - a) / (vmax - vmin)))


def choose_join(pager, catalog, scope, left, left_aliases, table, alias, join):
    """Pick a join strategy: for an equality, the cheaper of index join and hash join; else nested loop."""
    equi = []
    if join.on is not None:
        for conj in split_conjuncts(join.on):
            if not (isinstance(conj, ast.Binary) and conj.op == "="):
                continue
            for r, l in ((conj.left, conj.right), (conj.right, conj.left)):
                if (isinstance(r, ast.Column) and scope.owner(r) == alias and not aggregates_in(l)
                        and all(scope.owner(c) in left_aliases for c in column_refs(l))):
                    equi.append((r, l))
                    break
    indexed = {ix.column: ix for ix in catalog.indexes_on(table.name)}
    outer = left.est_rows if left.est_rows is not None else 1
    inner = catalog.row_count(table.name)
    hash_cost = inner * COST_HASH_BUILD_ROW + outer * COST_HASH_PROBE_ROW
    node = None
    for r, l in equi:
        if r.name in indexed:
            index = indexed[r.name]
            levels = BTree(pager, index.root).height() + BTree(pager, table.root).height()
            index_cost = outer * levels * COST_PER_TREE_LEVEL
            if hash_cost < index_cost:  # on a tie, prefer the index: it needs no memory for a hash table
                node = HashJoin(left, pager, table, alias, join.on, join.kind, f"{alias}.{r.name}", l)
            else:
                node = IndexNestedLoopJoin(left, pager, table, alias, join.on, join.kind, index, l)
            node.costs = (index_cost, hash_cost)
            break
    if node is None and equi:
        r, l = equi[0]
        node = HashJoin(left, pager, table, alias, join.on, join.kind, f"{alias}.{r.name}", l)
    if node is not None:
        node.est_rows = outer  # equi-join: about one match per outer row, as with a foreign key
        return node
    node = NestedLoopJoin(left, pager, table, alias, join.on, join.kind)
    node.est_rows = outer * inner if join.on is None else max(1, round(outer * inner * RANGE_SELECTIVITY))
    return node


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
    sources = []
    if stmt.table:
        sources.append((stmt.alias or stmt.table, catalog.table(stmt.table)))
        for j in stmt.joins:
            sources.append((j.alias or j.table, catalog.table(j.table)))
    aliases_seen = [a for a, _ in sources]
    if len(set(aliases_seen)) != len(aliases_seen):
        raise SchemaError("table name or alias used twice in FROM; give each one a distinct alias")
    scope = Scope(sources)

    item_exprs = [i.expr for i in stmt.items if i.expr is not None]
    if not sources and len(item_exprs) != len(stmt.items):
        raise SchemaError("SELECT * requires a FROM clause")
    out_aliases = {i.alias for i in stmt.items if i.alias}

    scope.check([stmt.where] + stmt.group_by + item_exprs)
    scope.check([stmt.having] + [o.expr for o in stmt.order_by], out_aliases)
    if stmt.where is not None and aggregates_in(stmt.where):
        raise SchemaError("aggregate functions are not allowed in WHERE")
    for g in stmt.group_by:
        if aggregates_in(g):
            raise SchemaError("aggregate functions are not allowed in GROUP BY")

    if not sources:
        node = SingleRow()
    else:
        first_alias, first = sources[0]
        node = choose_access_path(pager, catalog, first, stmt.where, scope.owned_by(first_alias), first_alias)
        for i, join in enumerate(stmt.joins, start=1):
            alias, table = sources[i]
            visible = {a for a, _ in sources[:i + 1]}
            scope.check([join.on])
            for c in column_refs(join.on) if join.on is not None else ():
                if scope.owner(c) not in visible:
                    raise SchemaError(f"ON clause references {c.key} before its table is joined")
            if join.on is not None and aggregates_in(join.on):
                raise SchemaError("aggregate functions are not allowed in ON")
            node = choose_join(pager, catalog, scope, node, visible - {alias}, table, alias, join)
    if stmt.where is not None:
        node = Filter(node, stmt.where)

    calls = []
    for e in item_exprs + ([stmt.having] if stmt.having else []) + [o.expr for o in stmt.order_by]:
        calls.extend(aggregates_in(e))
    if calls or stmt.group_by:
        empty = {}
        for alias, t in sources:
            empty.update(null_env(t, alias))
        node = Aggregate(node, stmt.group_by, calls, empty)
    elif stmt.having is not None:
        raise SchemaError("HAVING requires GROUP BY or an aggregate")

    items, columns = [], []
    for item in stmt.items:
        if item.expr is not None:
            items.append(("expr", item.expr, item.alias))
            columns.append(item.alias or item.expr.to_sql())
            continue
        if item.star_table is not None:
            if item.star_table not in scope.by_alias:
                raise SchemaError(f"no such table or alias: {item.star_table}")
            chosen = [(item.star_table, scope.by_alias[item.star_table])]
            label = f"{item.star_table}.*"
        else:
            chosen, label = sources, "*"
        keys = [f"{a}.{c}" for a, t in chosen for c in t.column_names]
        items.append(("keys", keys, label))
        columns.extend(c for _, t in chosen for c in t.column_names)

    node = Project(node, items)
    if stmt.having is not None:  # after Project so HAVING may use SELECT aliases
        node = Filter(node, stmt.having, label="Having")
    if stmt.order_by:
        node = Sort(node, stmt.order_by, len(columns))
    limit, offset = _const_int(stmt.limit, "LIMIT"), _const_int(stmt.offset, "OFFSET")
    if limit is not None or offset:
        node = Limit(node, limit, offset or 0)
    return node, columns


def plan_scan(pager, catalog, table, where):
    """Access path + filter, used by UPDATE and DELETE to find target rows."""
    scope = Scope([(table.name, table)])
    scope.check([where])
    if where is not None and aggregates_in(where):
        raise SchemaError("aggregate functions are not allowed in WHERE")
    node = choose_access_path(pager, catalog, table, where, scope.owned_by(table.name))
    return Filter(node, where) if where is not None else node
