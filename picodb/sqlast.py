"""AST node definitions produced by the parser."""

from dataclasses import dataclass, field
from typing import Optional


# ------------------------------------------------------------------ expressions
class Expr:
    def to_sql(self) -> str:
        raise NotImplementedError

    def __str__(self) -> str:
        return self.to_sql()


def _lit_sql(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return repr(v)


@dataclass(eq=False)
class Literal(Expr):
    value: object

    def to_sql(self):
        return _lit_sql(self.value)


@dataclass(eq=False)
class Param(Expr):
    index: int

    def to_sql(self):
        return "?"


@dataclass(eq=False)
class Column(Expr):
    name: str
    table: Optional[str] = None  # qualifier: table name or alias

    @property
    def key(self) -> str:
        """Key of this column in a row environment."""
        return f"{self.table}.{self.name}" if self.table else self.name

    def to_sql(self):
        return self.key


@dataclass(eq=False)
class Unary(Expr):
    op: str  # '-', '+', 'NOT'
    operand: Expr

    def to_sql(self):
        sep = " " if self.op == "NOT" else ""
        return f"{self.op}{sep}{self.operand.to_sql()}"


@dataclass(eq=False)
class Binary(Expr):
    op: str
    left: Expr
    right: Expr

    def to_sql(self):
        def wrap(e):
            s = e.to_sql()
            return f"({s})" if isinstance(e, Binary) and e.op in ("AND", "OR") and e.op != self.op else s
        return f"{wrap(self.left)} {self.op} {wrap(self.right)}"


@dataclass(eq=False)
class IsNull(Expr):
    operand: Expr
    negated: bool = False

    def to_sql(self):
        return f"{self.operand.to_sql()} IS {'NOT ' if self.negated else ''}NULL"


@dataclass(eq=False)
class Between(Expr):
    operand: Expr
    low: Expr
    high: Expr
    negated: bool = False

    def to_sql(self):
        neg = "NOT " if self.negated else ""
        return f"{self.operand.to_sql()} {neg}BETWEEN {self.low.to_sql()} AND {self.high.to_sql()}"


@dataclass(eq=False)
class InList(Expr):
    operand: Expr
    items: list
    negated: bool = False

    def to_sql(self):
        neg = "NOT " if self.negated else ""
        return f"{self.operand.to_sql()} {neg}IN ({', '.join(i.to_sql() for i in self.items)})"


@dataclass(eq=False)
class Like(Expr):
    operand: Expr
    pattern: Expr
    negated: bool = False

    def to_sql(self):
        neg = "NOT " if self.negated else ""
        return f"{self.operand.to_sql()} {neg}LIKE {self.pattern.to_sql()}"


@dataclass(eq=False)
class Subquery(Expr):
    """A parenthesised SELECT used as a value or as the list of an IN."""
    select: object

    def to_sql(self):
        return "(subquery)"


@dataclass(eq=False)
class Exists(Expr):
    select: object

    def to_sql(self):
        return "EXISTS (subquery)"


@dataclass(eq=False)
class Correlated(Expr):
    """A subquery that refers to the outer query, so it runs once per outer row.

    ``kind`` is 'scalar', 'exists' or 'in'; ``runner(env)`` (set by the
    database) returns the subquery's rows for the outer row ``env``.
    """
    kind: str
    select: object
    operand: Optional[Expr] = None
    negated: bool = False
    runner: object = None

    def to_sql(self):
        if self.kind == "exists":
            return "EXISTS (correlated subquery)"
        if self.kind == "in":
            neg = "NOT " if self.negated else ""
            return f"{self.operand.to_sql()} {neg}IN (correlated subquery)"
        return "(correlated subquery)"


@dataclass(eq=False)
class FuncCall(Expr):
    name: str
    args: list
    star: bool = False

    def to_sql(self):
        inner = "*" if self.star else ", ".join(a.to_sql() for a in self.args)
        return f"{self.name.upper()}({inner})"


# ------------------------------------------------------------------- statements
@dataclass
class ColumnDef:
    name: str
    type: str
    primary_key: bool = False
    not_null: bool = False
    unique: bool = False


@dataclass
class CreateTable:
    name: str
    columns: list
    if_not_exists: bool = False


@dataclass
class CreateIndex:
    name: str
    table: str
    column: str
    unique: bool = False
    if_not_exists: bool = False


@dataclass
class DropTable:
    name: str
    if_exists: bool = False


@dataclass
class DropIndex:
    name: str
    if_exists: bool = False


@dataclass
class Insert:
    table: str
    columns: Optional[list]
    rows: list


@dataclass
class SelectItem:
    expr: Optional[Expr]   # None means '*' (or 'table.*' when star_table is set)
    alias: Optional[str] = None
    star_table: Optional[str] = None


@dataclass
class Join:
    kind: str              # 'INNER', 'LEFT' or 'CROSS'
    table: str
    alias: Optional[str] = None
    on: Optional[Expr] = None


@dataclass
class OrderItem:
    expr: Expr
    desc: bool = False


@dataclass
class Select:
    items: list
    table: Optional[str] = None
    alias: Optional[str] = None
    joins: list = field(default_factory=list)
    where: Optional[Expr] = None
    group_by: list = field(default_factory=list)
    having: Optional[Expr] = None
    order_by: list = field(default_factory=list)
    limit: Optional[Expr] = None
    offset: Optional[Expr] = None


@dataclass
class Update:
    table: str
    assignments: list  # [(column, Expr)]
    where: Optional[Expr] = None


@dataclass
class Delete:
    table: str
    where: Optional[Expr] = None


@dataclass
class Begin:
    pass


@dataclass
class Commit:
    pass


@dataclass
class Rollback:
    pass


@dataclass
class Explain:
    statement: object
