"""System catalog: table and index metadata, persisted in its own B+tree."""

from dataclasses import dataclass, field

from .btree import BTree
from .errors import SchemaError


@dataclass
class ColumnInfo:
    name: str
    type: str
    primary_key: bool = False
    not_null: bool = False
    unique: bool = False


@dataclass
class TableInfo:
    name: str
    root: int
    columns: list
    _pos: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        self._pos = {c.name: i for i, c in enumerate(self.columns)}

    @property
    def column_names(self) -> list:
        return [c.name for c in self.columns]

    def has(self, name: str) -> bool:
        return name in self._pos

    def position(self, name: str) -> int:
        try:
            return self._pos[name]
        except KeyError:
            raise SchemaError(f"table {self.name} has no column {name}") from None

    def column(self, name: str) -> ColumnInfo:
        return self.columns[self.position(name)]

    def to_sql(self) -> str:
        parts = []
        for c in self.columns:
            s = f"{c.name} {c.type}"
            if c.primary_key:
                s += " PRIMARY KEY"
            else:
                if c.not_null:
                    s += " NOT NULL"
                if c.unique:
                    s += " UNIQUE"
            parts.append(s)
        return f"CREATE TABLE {self.name} ({', '.join(parts)})"


@dataclass
class IndexInfo:
    name: str
    table: str
    column: str
    root: int
    unique: bool
    auto: bool = False  # created implicitly for PRIMARY KEY / UNIQUE

    def to_sql(self) -> str:
        u = "UNIQUE " if self.unique else ""
        return f"CREATE {u}INDEX {self.name} ON {self.table} ({self.column})"


class Catalog:
    def __init__(self, pager):
        self.tree = BTree(pager, pager.catalog_root)
        self.load()

    def load(self) -> None:
        self._row_counts: dict[str, int] = {}  # cached table sizes for the planner
        self.tables: dict[str, TableInfo] = {}
        self.indexes: dict[str, IndexInfo] = {}
        for (kind, name), v in self.tree.scan():
            if kind == "table":
                root, cols = v
                self.tables[name] = TableInfo(name, root, [ColumnInfo(*c) for c in cols])
            else:
                self.indexes[name] = IndexInfo(name, *v)

    def row_count(self, name: str) -> int:
        """Rows in a table: counted once by walking its leaves, then kept up to date by DML."""
        n = self._row_counts.get(name)
        if n is None:
            n = self._row_counts[name] = sum(1 for _ in BTree(self.tree.pager, self.table(name).root).scan())
        return n

    def adjust_row_count(self, name: str, delta: int) -> None:
        if name in self._row_counts:
            self._row_counts[name] += delta

    def table(self, name: str) -> TableInfo:
        try:
            return self.tables[name]
        except KeyError:
            raise SchemaError(f"no such table: {name}") from None

    def indexes_on(self, table: str) -> list:
        return [ix for ix in self.indexes.values() if ix.table == table]

    def add_table(self, t: TableInfo) -> None:
        cols = [(c.name, c.type, c.primary_key, c.not_null, c.unique) for c in t.columns]
        self.tree.insert(("table", t.name), (t.root, cols))
        self.tables[t.name] = t

    def add_index(self, ix: IndexInfo) -> None:
        self.tree.insert(("index", ix.name), (ix.table, ix.column, ix.root, ix.unique, ix.auto))
        self.indexes[ix.name] = ix

    def drop_index(self, name: str) -> None:
        self.tree.delete(("index", name))
        del self.indexes[name]

    def drop_table(self, name: str) -> None:
        for ix in self.indexes_on(name):
            self.drop_index(ix.name)
        self.tree.delete(("table", name))
        del self.tables[name]
        self._row_counts.pop(name, None)
