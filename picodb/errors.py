"""Exception hierarchy. Every error a user can trigger derives from PicoDBError."""


class PicoDBError(Exception):
    """Base class for all database errors."""


class SQLSyntaxError(PicoDBError):
    """The SQL text could not be tokenized or parsed."""

    def __init__(self, message: str, sql: str = "", pos: int = -1):
        if sql and pos >= 0:
            line = sql.count("\n", 0, pos) + 1
            col = pos - (sql.rfind("\n", 0, pos) + 1) + 1
            message = f"{message} (line {line}, column {col})"
        super().__init__(message)


class SchemaError(PicoDBError):
    """Unknown table/column, duplicate definitions, etc."""


class ConstraintError(PicoDBError):
    """NOT NULL / UNIQUE / PRIMARY KEY violations."""


class TypeMismatch(PicoDBError):
    """A value does not fit the declared column type or operator."""


class TransactionError(PicoDBError):
    """Misuse of BEGIN / COMMIT / ROLLBACK."""


class StorageError(PicoDBError):
    """Corrupt file, oversized row, or other storage-level failure."""


class DuplicateKey(StorageError):
    """Raised by the B+tree when inserting a key that already exists."""


class SimulatedCrash(Exception):
    """Raised by the pager's fault-injection hooks (tests only).

    Deliberately NOT a PicoDBError so nothing in the engine catches it:
    it models the process dying mid-commit.
    """
