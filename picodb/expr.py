"""Expression evaluation with SQL NULL (three-valued) semantics.

A single total ordering, ``sort_key``, is used for comparisons, ORDER BY,
GROUP BY and index keys. Using the *same* ordering everywhere is what makes
index scans provably return the same rows as full table scans.
Ordering across types follows SQLite: NULL < numbers < text.
"""

import re
from functools import lru_cache

from . import sqlast as ast
from .errors import SchemaError, TypeMismatch

AGGREGATES = {"count", "sum", "min", "max", "avg"}
ROWID = "rowid"
_ROWID_KEY = "__rowid__"
_AGG_KEY = "__agg__"


def sort_key(v):
    if v is None:
        return (0,)
    if isinstance(v, (int, float)):
        return (1, v)
    if isinstance(v, str):
        return (2, v)
    return (3, bytes(v))


def truthy(v) -> bool:
    """WHERE/HAVING semantics: NULL and 0 are false."""
    return v is not None and v != 0 and v != ""


def _bool(b):
    return None if b is None else (1 if b else 0)


def _num(v, op):
    if isinstance(v, (int, float)):
        return v
    raise TypeMismatch(f"operator {op} needs numbers, got {type(v).__name__} {v!r}")


@lru_cache(maxsize=256)
def _like_regex(pattern: str):
    parts = []
    for ch in pattern:
        if ch == "%":
            parts.append(".*")
        elif ch == "_":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


def _compare(op, a, b):
    if a is None or b is None:
        return None
    ka, kb = sort_key(a), sort_key(b)
    if op == "=":
        return ka == kb
    if op == "!=":
        return ka != kb
    if op == "<":
        return ka < kb
    if op == "<=":
        return ka <= kb
    if op == ">":
        return ka > kb
    return ka >= kb


def _arith(op, a, b):
    if a is None or b is None:
        return None
    if op == "||":
        return _to_text(a) + _to_text(b)
    a, b = _num(a, op), _num(b, op)
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if b == 0:
        return None  # division by zero yields NULL (SQLite behaviour)
    if op == "/":
        if isinstance(a, int) and isinstance(b, int):
            q = abs(a) // abs(b)
            return q if (a >= 0) == (b >= 0) else -q
        return a / b
    if op == "%":
        if isinstance(a, int) and isinstance(b, int):
            r = abs(a) % abs(b)
            return r if a >= 0 else -r
        raise TypeMismatch("% needs integers")
    raise AssertionError(op)


def _to_text(v):
    if isinstance(v, float) and v.is_integer():
        return f"{v:.1f}"
    return str(v)


def evaluate(e: ast.Expr, env: dict):
    t = type(e)
    if t is ast.Literal:
        return e.value
    if t is ast.Column:
        try:
            return env[e.key]
        except KeyError:
            if e.name == ROWID and e.table is None and _ROWID_KEY in env:
                return env[_ROWID_KEY]
            raise SchemaError(f"no such column: {e.key}") from None
    if t is ast.Binary:
        op = e.op
        if op == "AND":
            a = evaluate(e.left, env)
            if a is not None and not truthy(a):
                return 0
            b = evaluate(e.right, env)
            if b is not None and not truthy(b):
                return 0
            return None if a is None or b is None else 1
        if op == "OR":
            a = evaluate(e.left, env)
            if truthy(a):
                return 1
            b = evaluate(e.right, env)
            if truthy(b):
                return 1
            return None if a is None or b is None else 0
        a, b = evaluate(e.left, env), evaluate(e.right, env)
        if op in ("=", "!=", "<", "<=", ">", ">="):
            return _bool(_compare(op, a, b))
        return _arith(op, a, b)
    if t is ast.Unary:
        v = evaluate(e.operand, env)
        if e.op == "NOT":
            return None if v is None else _bool(not truthy(v))
        if v is None:
            return None
        return -_num(v, "-") if e.op == "-" else _num(v, "+")
    if t is ast.IsNull:
        isnull = evaluate(e.operand, env) is None
        return _bool(isnull != e.negated)
    if t is ast.Between:
        v = evaluate(e.operand, env)
        lo = _compare(">=", v, evaluate(e.low, env))
        hi = _compare("<=", v, evaluate(e.high, env))
        if lo is False or hi is False:
            r = False
        elif lo is None or hi is None:
            r = None
        else:
            r = True
        return _bool(r if r is None or not e.negated else not r)
    if t is ast.InList:
        if not e.items:  # e.g. an IN subquery that returned no rows
            return _bool(e.negated)
        v = evaluate(e.operand, env)
        if v is None:
            return None
        saw_null = False
        for item in e.items:
            iv = evaluate(item, env)
            if iv is None:
                saw_null = True
            elif sort_key(iv) == sort_key(v):
                return _bool(not e.negated)
        return None if saw_null else _bool(e.negated)
    if t is ast.Like:
        v, p = evaluate(e.operand, env), evaluate(e.pattern, env)
        if v is None or p is None:
            return None
        matched = _like_regex(_to_text(p)).fullmatch(_to_text(v)) is not None
        return _bool(matched != e.negated)
    if t is ast.FuncCall:
        if e.name in AGGREGATES:
            aggs = env.get(_AGG_KEY)
            if aggs is None or id(e) not in aggs:
                raise SchemaError(f"misuse of aggregate function {e.name.upper()}()")
            return aggs[id(e)]
        return _scalar(e, [evaluate(a, env) for a in e.args])
    if t is ast.Param:
        raise SchemaError("unbound parameter")
    if t is ast.Correlated:
        rows = e.runner(env)
        if e.kind == "exists":
            return 1 if rows else 0
        if e.kind == "scalar":
            return rows[0][0] if rows else None
        items = [ast.Literal(r[0]) for r in rows]
        return evaluate(ast.InList(ast.Literal(evaluate(e.operand, env)), items, e.negated), env)
    if t in (ast.Subquery, ast.Exists):
        raise SchemaError("subquery was not materialized")
    raise TypeError(f"cannot evaluate {t.__name__}")


def _scalar(e: ast.FuncCall, args):
    name = e.name

    def arity(n):
        if len(args) != n:
            raise SchemaError(f"{name.upper()}() takes {n} argument(s)")

    if name == "coalesce":
        return next((a for a in args if a is not None), None)
    if name in ("lower", "upper", "length", "abs", "typeof"):
        arity(1)
        (a,) = args
        if name == "typeof":
            return {type(None): "null", int: "integer", float: "real", str: "text"}.get(type(a), "blob")
        if a is None:
            return None
        if name == "lower":
            return _to_text(a).lower()
        if name == "upper":
            return _to_text(a).upper()
        if name == "length":
            return len(_to_text(a))
        return abs(_num(a, "ABS"))
    if name == "round":
        if len(args) not in (1, 2):
            raise SchemaError("ROUND() takes 1 or 2 arguments")
        if args[0] is None:
            return None
        digits = args[1] if len(args) == 2 and args[1] is not None else 0
        return float(round(_num(args[0], "ROUND"), int(digits)))
    raise SchemaError(f"no such function: {name.upper()}")


# ----------------------------------------------------------------- tree walks
def walk(e):
    """Yield every expression node in the tree (pre-order)."""
    yield e
    if isinstance(e, (ast.Binary,)):
        yield from walk(e.left)
        yield from walk(e.right)
    elif isinstance(e, (ast.Unary, ast.IsNull)):
        yield from walk(e.operand)
    elif isinstance(e, ast.Between):
        yield from walk(e.operand)
        yield from walk(e.low)
        yield from walk(e.high)
    elif isinstance(e, ast.InList):
        yield from walk(e.operand)
        for i in e.items:
            yield from walk(i)
    elif isinstance(e, ast.Like):
        yield from walk(e.operand)
        yield from walk(e.pattern)
    elif isinstance(e, ast.FuncCall):
        for a in e.args:
            yield from walk(a)
    elif isinstance(e, ast.Correlated) and e.operand is not None:
        yield from walk(e.operand)


def aggregates_in(e) -> list:
    return [n for n in walk(e) if isinstance(n, ast.FuncCall) and n.name in AGGREGATES]


def column_refs(e) -> list:
    return [n for n in walk(e) if isinstance(n, ast.Column)]


def columns_in(e) -> set:
    return {n.key for n in column_refs(e)}


def is_constant(e) -> bool:
    return (not columns_in(e) and not aggregates_in(e)
            and not any(isinstance(n, ast.Correlated) for n in walk(e)))


class Accumulator:
    """Incremental state for one aggregate call within one group."""

    def __init__(self, call: ast.FuncCall):
        if call.star and call.name != "count":
            raise SchemaError(f"{call.name.upper()}(*) is not valid")
        if not call.star and len(call.args) != 1:
            raise SchemaError(f"{call.name.upper()}() takes exactly one argument")
        for a in call.args:
            if aggregates_in(a):
                raise SchemaError("aggregate functions cannot be nested")
        self.call = call
        self.count = 0
        self.value = None

    def add(self, env) -> None:
        c = self.call
        if c.star:
            self.count += 1
            return
        v = evaluate(c.args[0], env)
        if v is None:
            return
        self.count += 1
        if c.name in ("sum", "avg"):
            self.value = _num(v, c.name.upper()) if self.value is None else self.value + _num(v, c.name.upper())
        elif c.name == "min":
            if self.value is None or sort_key(v) < sort_key(self.value):
                self.value = v
        elif c.name == "max":
            if self.value is None or sort_key(v) > sort_key(self.value):
                self.value = v

    def result(self):
        name = self.call.name
        if name == "count":
            return self.count
        if name == "avg":
            return None if self.count == 0 else self.value / self.count
        return self.value
