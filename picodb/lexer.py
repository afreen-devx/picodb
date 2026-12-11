"""Hand-written SQL tokenizer."""

from dataclasses import dataclass

from .errors import SQLSyntaxError

KEYWORDS = {
    "SELECT", "FROM", "WHERE", "INSERT", "INTO", "VALUES", "UPDATE", "SET",
    "DELETE", "CREATE", "TABLE", "INDEX", "UNIQUE", "ON", "DROP", "PRIMARY",
    "KEY", "NOT", "NULL", "AND", "OR", "IS", "IN", "BETWEEN", "LIKE", "AS",
    "ORDER", "BY", "ASC", "DESC", "LIMIT", "OFFSET", "GROUP", "HAVING",
    "BEGIN", "COMMIT", "ROLLBACK", "TRANSACTION", "EXPLAIN", "TRUE", "FALSE",
    "IF", "EXISTS", "JOIN", "INNER", "LEFT", "OUTER", "CROSS",
}

_TWO_CHAR = {"<=", ">=", "!=", "<>", "||"}
_ONE_CHAR = set("(),;*+-/%=<>.")


@dataclass(frozen=True)
class Token:
    kind: str   # KW, IDENT, NUMBER, STRING, OP, PARAM, EOF
    value: object
    pos: int


def tokenize(sql: str) -> list[Token]:
    tokens: list[Token] = []
    i, n, params = 0, len(sql), 0
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
        elif c.isalpha() or c == "_":
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            word = sql[i:j]
            upper = word.upper()
            if upper in KEYWORDS:
                tokens.append(Token("KW", upper, i))
            else:
                tokens.append(Token("IDENT", word.lower(), i))
            i = j
        elif c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit()):
            j, is_float = i, False
            while j < n and (sql[j].isdigit() or (sql[j] == "." and not is_float)):
                is_float |= sql[j] == "."
                j += 1
            if j < n and sql[j] in "eE":
                k = j + 1
                if k < n and sql[k] in "+-":
                    k += 1
                if k < n and sql[k].isdigit():
                    j, is_float = k, True
                    while j < n and sql[j].isdigit():
                        j += 1
            if j < n and (sql[j].isalpha() or sql[j] == "_"):
                raise SQLSyntaxError("malformed number", sql, i)
            text = sql[i:j]
            tokens.append(Token("NUMBER", float(text) if is_float else int(text), i))
            i = j
        elif c in "'\"":
            j, buf = i + 1, []
            while True:
                if j >= n:
                    what = "string literal" if c == "'" else "quoted identifier"
                    raise SQLSyntaxError(f"unterminated {what}", sql, i)
                if sql[j] == c:
                    if j + 1 < n and sql[j + 1] == c:  # doubled quote = escaped quote
                        buf.append(c)
                        j += 2
                        continue
                    break
                buf.append(sql[j])
                j += 1
            text = "".join(buf)
            tokens.append(Token("STRING", text, i) if c == "'" else Token("IDENT", text.lower(), i))
            i = j + 1
        elif c == "?":
            tokens.append(Token("PARAM", params, i))
            params += 1
            i += 1
        elif sql[i:i + 2] in _TWO_CHAR:
            tokens.append(Token("OP", sql[i:i + 2], i))
            i += 2
        elif c in _ONE_CHAR:
            tokens.append(Token("OP", c, i))
            i += 1
        else:
            raise SQLSyntaxError(f"unexpected character {c!r}", sql, i)
    tokens.append(Token("EOF", None, n))
    return tokens
