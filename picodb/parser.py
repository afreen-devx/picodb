"""Recursive-descent SQL parser.

Expression precedence, lowest to highest:
    OR  <  AND  <  NOT  <  comparison / IS / IN / BETWEEN / LIKE
        <  + - ||  <  * / %  <  unary -  <  primary
"""

from . import sqlast as ast
from .errors import SQLSyntaxError
from .lexer import Token, tokenize

COMPARISON_OPS = {"=", "!=", "<>", "<", "<=", ">", ">="}
TYPE_ALIASES = {
    "INT": "INTEGER", "INTEGER": "INTEGER", "BIGINT": "INTEGER", "SMALLINT": "INTEGER",
    "BOOLEAN": "INTEGER", "BOOL": "INTEGER",
    "REAL": "REAL", "FLOAT": "REAL", "DOUBLE": "REAL", "NUMERIC": "REAL", "DECIMAL": "REAL",
    "TEXT": "TEXT", "VARCHAR": "TEXT", "CHAR": "TEXT", "STRING": "TEXT",
}


def parse(sql: str) -> list:
    """Parse a script containing one or more ';'-separated statements."""
    return Parser(sql).parse_script()


class Parser:
    def __init__(self, sql: str):
        self.sql = sql
        self.tokens = tokenize(sql)
        self.i = 0

    # ---------------------------------------------------------------- plumbing
    @property
    def tok(self) -> Token:
        return self.tokens[self.i]

    def advance(self) -> Token:
        t = self.tokens[self.i]
        self.i += 1
        return t

    def error(self, msg: str, tok: Token = None):
        tok = tok or self.tok
        found = "end of input" if tok.kind == "EOF" else repr(str(tok.value))
        return SQLSyntaxError(f"{msg}, found {found}", self.sql, tok.pos)

    def is_kw(self, *kws) -> bool:
        return self.tok.kind == "KW" and self.tok.value in kws

    def accept_kw(self, *kws) -> bool:
        if self.is_kw(*kws):
            self.i += 1
            return True
        return False

    def expect_kw(self, kw: str) -> None:
        if not self.accept_kw(kw):
            raise self.error(f"expected {kw}")

    def is_op(self, op: str) -> bool:
        return self.tok.kind == "OP" and self.tok.value == op

    def accept_op(self, op: str) -> bool:
        if self.is_op(op):
            self.i += 1
            return True
        return False

    def expect_op(self, op: str) -> None:
        if not self.accept_op(op):
            raise self.error(f"expected '{op}'")

    def ident(self, what: str = "identifier") -> str:
        if self.tok.kind != "IDENT":
            raise self.error(f"expected {what}")
        return self.advance().value

    def comma_list(self, item):
        out = [item()]
        while self.accept_op(","):
            out.append(item())
        return out

    # -------------------------------------------------------------- statements
    def parse_script(self) -> list:
        stmts = []
        while True:
            while self.accept_op(";"):
                pass
            if self.tok.kind == "EOF":
                return stmts
            stmts.append(self.statement())
            if not self.accept_op(";") and self.tok.kind != "EOF":
                raise self.error("expected ';' or end of input")

    def statement(self):
        t = self.tok
        if self.accept_kw("EXPLAIN"):
            return ast.Explain(self.statement())
        if self.is_kw("SELECT"):
            return self.select()
        if self.accept_kw("INSERT"):
            return self.insert()
        if self.accept_kw("UPDATE"):
            return self.update()
        if self.accept_kw("DELETE"):
            return self.delete()
        if self.accept_kw("CREATE"):
            return self.create()
        if self.accept_kw("DROP"):
            return self.drop()
        if self.accept_kw("BEGIN"):
            self.accept_kw("TRANSACTION")
            return ast.Begin()
        if self.accept_kw("COMMIT"):
            self.accept_kw("TRANSACTION")
            return ast.Commit()
        if self.accept_kw("ROLLBACK"):
            self.accept_kw("TRANSACTION")
            return ast.Rollback()
        raise self.error("expected a statement", t)

    def if_not_exists(self) -> bool:
        if self.accept_kw("IF"):
            self.expect_kw("NOT")
            self.expect_kw("EXISTS")
            return True
        return False

    def create(self):
        unique = self.accept_kw("UNIQUE")
        if self.accept_kw("INDEX"):
            ine = self.if_not_exists()
            name = self.ident("index name")
            self.expect_kw("ON")
            table = self.ident("table name")
            self.expect_op("(")
            column = self.ident("column name")
            self.expect_op(")")
            return ast.CreateIndex(name, table, column, unique, ine)
        if unique:
            raise self.error("expected INDEX")
        self.expect_kw("TABLE")
        ine = self.if_not_exists()
        name = self.ident("table name")
        self.expect_op("(")
        cols = self.comma_list(self.column_def)
        self.expect_op(")")
        return ast.CreateTable(name, cols, ine)

    def column_def(self) -> ast.ColumnDef:
        name = self.ident("column name")
        if self.tok.kind != "IDENT" or self.tok.value.upper() not in TYPE_ALIASES:
            raise self.error("expected a column type (INTEGER, REAL or TEXT)")
        col = ast.ColumnDef(name, TYPE_ALIASES[self.advance().value.upper()])
        if self.accept_op("("):  # VARCHAR(255) etc. — length accepted, not enforced
            if self.tok.kind != "NUMBER":
                raise self.error("expected type length")
            self.advance()
            self.expect_op(")")
        while True:
            if self.accept_kw("PRIMARY"):
                self.expect_kw("KEY")
                col.primary_key = col.not_null = col.unique = True
            elif self.accept_kw("NOT"):
                self.expect_kw("NULL")
                col.not_null = True
            elif self.accept_kw("UNIQUE"):
                col.unique = True
            elif self.accept_kw("NULL"):
                pass
            else:
                return col

    def drop(self):
        is_index = self.accept_kw("INDEX")
        if not is_index:
            self.expect_kw("TABLE")
        if_exists = False
        if self.accept_kw("IF"):
            self.expect_kw("EXISTS")
            if_exists = True
        name = self.ident()
        return ast.DropIndex(name, if_exists) if is_index else ast.DropTable(name, if_exists)

    def insert(self):
        self.expect_kw("INTO")
        table = self.ident("table name")
        columns = None
        if self.accept_op("("):
            columns = self.comma_list(lambda: self.ident("column name"))
            self.expect_op(")")
        self.expect_kw("VALUES")

        def row():
            self.expect_op("(")
            vals = self.comma_list(self.expr)
            self.expect_op(")")
            return vals

        return ast.Insert(table, columns, self.comma_list(row))

    def update(self):
        table = self.ident("table name")
        self.expect_kw("SET")

        def assignment():
            col = self.ident("column name")
            self.expect_op("=")
            return col, self.expr()

        assigns = self.comma_list(assignment)
        where = self.expr() if self.accept_kw("WHERE") else None
        return ast.Update(table, assigns, where)

    def delete(self):
        self.expect_kw("FROM")
        table = self.ident("table name")
        where = self.expr() if self.accept_kw("WHERE") else None
        return ast.Delete(table, where)

    def select(self):
        self.expect_kw("SELECT")
        stmt = ast.Select(self.comma_list(self.select_item))
        if self.accept_kw("FROM"):
            stmt.table, stmt.alias = self.table_ref()
            stmt.joins = self.joins()
        if self.accept_kw("WHERE"):
            stmt.where = self.expr()
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            stmt.group_by = self.comma_list(self.expr)
        if self.accept_kw("HAVING"):
            stmt.having = self.expr()
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            stmt.order_by = self.comma_list(self.order_item)
        if self.accept_kw("LIMIT"):
            stmt.limit = self.expr()
            if self.accept_kw("OFFSET"):
                stmt.offset = self.expr()
        return stmt

    def table_ref(self):
        name = self.ident("table name")
        alias = None
        if self.accept_kw("AS"):
            alias = self.ident("table alias")
        elif self.tok.kind == "IDENT":
            alias = self.advance().value
        return name, alias

    def joins(self) -> list:
        out = []
        while True:
            if self.accept_op(","):
                kind = "CROSS"
            elif self.accept_kw("CROSS"):
                self.expect_kw("JOIN")
                kind = "CROSS"
            elif self.accept_kw("LEFT"):
                self.accept_kw("OUTER")
                self.expect_kw("JOIN")
                kind = "LEFT"
            elif self.accept_kw("INNER"):
                self.expect_kw("JOIN")
                kind = "INNER"
            elif self.accept_kw("JOIN"):
                kind = "INNER"
            else:
                return out
            table, alias = self.table_ref()
            on = None
            if kind != "CROSS":
                self.expect_kw("ON")
                on = self.expr()
            out.append(ast.Join(kind, table, alias, on))

    def select_item(self) -> ast.SelectItem:
        if self.accept_op("*"):
            return ast.SelectItem(None)
        nxt, nxt2 = self.tokens[self.i + 1], self.tokens[min(self.i + 2, len(self.tokens) - 1)]
        if (self.tok.kind == "IDENT" and nxt.kind == "OP" and nxt.value == "."
                and nxt2.kind == "OP" and nxt2.value == "*"):
            table = self.advance().value
            self.i += 2
            return ast.SelectItem(None, star_table=table)
        expr = self.expr()
        alias = None
        if self.accept_kw("AS"):
            alias = self.ident("alias")
        elif self.tok.kind == "IDENT":
            alias = self.advance().value
        return ast.SelectItem(expr, alias)

    def order_item(self) -> ast.OrderItem:
        expr = self.expr()
        desc = False
        if self.accept_kw("DESC"):
            desc = True
        else:
            self.accept_kw("ASC")
        return ast.OrderItem(expr, desc)

    # ------------------------------------------------------------- expressions
    def expr(self) -> ast.Expr:
        return self.or_expr()

    def or_expr(self):
        left = self.and_expr()
        while self.accept_kw("OR"):
            left = ast.Binary("OR", left, self.and_expr())
        return left

    def and_expr(self):
        left = self.not_expr()
        while self.accept_kw("AND"):
            left = ast.Binary("AND", left, self.not_expr())
        return left

    def not_expr(self):
        if self.accept_kw("NOT"):
            return ast.Unary("NOT", self.not_expr())
        return self.comparison()

    def comparison(self):
        left = self.additive()
        if self.accept_kw("IS"):
            negated = self.accept_kw("NOT")
            self.expect_kw("NULL")
            return ast.IsNull(left, negated)
        negated = self.accept_kw("NOT")
        if self.accept_kw("BETWEEN"):
            low = self.additive()
            self.expect_kw("AND")
            return ast.Between(left, low, self.additive(), negated)
        if self.accept_kw("IN"):
            self.expect_op("(")
            if self.is_kw("SELECT"):
                items = [ast.Subquery(self.select())]
            else:
                items = self.comma_list(self.expr)
            self.expect_op(")")
            return ast.InList(left, items, negated)
        if self.accept_kw("LIKE"):
            return ast.Like(left, self.additive(), negated)
        if negated:
            raise self.error("expected BETWEEN, IN or LIKE after NOT")
        if self.tok.kind == "OP" and self.tok.value in COMPARISON_OPS:
            op = self.advance().value
            op = "!=" if op == "<>" else op
            return ast.Binary(op, left, self.additive())
        return left

    def additive(self):
        left = self.multiplicative()
        while self.tok.kind == "OP" and self.tok.value in ("+", "-", "||"):
            op = self.advance().value
            left = ast.Binary(op, left, self.multiplicative())
        return left

    def multiplicative(self):
        left = self.unary()
        while self.tok.kind == "OP" and self.tok.value in ("*", "/", "%"):
            op = self.advance().value
            left = ast.Binary(op, left, self.unary())
        return left

    def unary(self):
        if self.tok.kind == "OP" and self.tok.value in ("-", "+"):
            op = self.advance().value
            operand = self.unary()
            if isinstance(operand, ast.Literal) and isinstance(operand.value, (int, float)):
                return ast.Literal(-operand.value if op == "-" else operand.value)
            return ast.Unary(op, operand)
        return self.primary()

    def primary(self):
        t = self.tok
        if t.kind in ("NUMBER", "STRING"):
            self.advance()
            return ast.Literal(t.value)
        if t.kind == "PARAM":
            self.advance()
            return ast.Param(t.value)
        if self.accept_kw("NULL"):
            return ast.Literal(None)
        if self.accept_kw("TRUE"):
            return ast.Literal(1)
        if self.accept_kw("FALSE"):
            return ast.Literal(0)
        if self.accept_kw("EXISTS"):
            self.expect_op("(")
            sel = self.select()
            self.expect_op(")")
            return ast.Exists(sel)
        if t.kind == "IDENT":
            name = self.advance().value
            if self.accept_op("("):
                if self.accept_op("*"):
                    self.expect_op(")")
                    return ast.FuncCall(name, [], star=True)
                args = [] if self.is_op(")") else self.comma_list(self.expr)
                self.expect_op(")")
                return ast.FuncCall(name, args)
            if self.accept_op("."):
                return ast.Column(self.ident("column name"), table=name)
            return ast.Column(name)
        if self.accept_op("("):
            if self.is_kw("SELECT"):
                sel = self.select()
                self.expect_op(")")
                return ast.Subquery(sel)
            e = self.expr()
            self.expect_op(")")
            return e
        raise self.error("expected an expression")
