"""PicoDB — a small relational database engine written from scratch.

    >>> import picodb
    >>> db = picodb.connect("app.db")
    >>> db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    >>> db.execute("INSERT INTO users VALUES (?, ?)", (1, "Ada"))
    >>> db.query("SELECT name FROM users WHERE id = 1")
    [('Ada',)]
"""

from .database import Database, Result, connect
from .errors import (ConstraintError, PicoDBError, SchemaError, SQLSyntaxError,
                     StorageError, TransactionError, TypeMismatch)

__version__ = "1.0.0"
__all__ = [
    "connect", "Database", "Result", "PicoDBError", "SQLSyntaxError", "SchemaError",
    "ConstraintError", "TypeMismatch", "TransactionError", "StorageError",
]
