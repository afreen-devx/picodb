"""Interactive shell:  python -m picodb [database-file]"""

import argparse
import sys
import time

from . import __version__
from .database import Database
from .errors import PicoDBError

HELP = """\
Statements end with ';'. Meta-commands:
  .tables              list tables
  .schema [TABLE]      show CREATE statements
  .stats [TABLE]       B+tree shape and pager I/O counters
  .timer on|off        print execution time
  .read FILE           execute SQL from a file
  .help                this message
  .quit                exit
"""


def format_table(columns, rows, max_width=120) -> str:
    def cell(v):
        s = "NULL" if v is None else str(v)
        return s if len(s) <= max_width else s[: max_width - 1] + "…"

    body = [[cell(v) for v in r] for r in rows]
    widths = [len(c) for c in columns]
    for r in body:
        widths = [max(w, len(v)) for w, v in zip(widths, r)]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def line(vals):
        return "| " + " | ".join(v.ljust(w) for v, w in zip(vals, widths)) + " |"

    out = [sep, line(columns), sep] + [line(r) for r in body] + [sep]
    return "\n".join(out)


class Shell:
    def __init__(self, db: Database, out=sys.stdout):
        self.db, self.out, self.timer = db, out, False

    def print(self, *a):
        print(*a, file=self.out)

    def run_sql(self, sql: str) -> None:
        t0 = time.perf_counter()
        try:
            res = self.db.execute(sql)
        except PicoDBError as e:
            self.print(f"Error: {e}")
            return
        elapsed = (time.perf_counter() - t0) * 1000
        if res.columns:
            self.print(format_table(res.columns, res.rows))
            self.print(f"({len(res.rows)} row{'s' if len(res.rows) != 1 else ''})")
        elif res.message:
            self.print(res.message)
        if self.timer:
            self.print(f"Time: {elapsed:.2f} ms")

    def meta(self, line: str) -> bool:
        parts = line.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in (".quit", ".exit"):
            return False
        if cmd == ".help":
            self.print(HELP)
        elif cmd == ".tables":
            self.print("  ".join(self.db.tables()) or "(no tables)")
        elif cmd == ".schema":
            try:
                self.print("\n".join(self.db.schema(args[0] if args else None)) or "(empty)")
            except PicoDBError as e:
                self.print(f"Error: {e}")
        elif cmd == ".stats":
            from .btree import BTree
            for name in (args or self.db.tables()):
                try:
                    t = self.db.catalog.table(name)
                except PicoDBError as e:
                    self.print(f"Error: {e}")
                    continue
                self.print(f"{name}: {BTree(self.db.pager, t.root).stats()}")
            self.print(f"pager: {self.db.pager.stats}, pages={self.db.pager.page_count}")
        elif cmd == ".timer":
            self.timer = bool(args) and args[0].lower() == "on"
            self.print(f"timer {'on' if self.timer else 'off'}")
        elif cmd == ".read":
            if not args:
                self.print("usage: .read FILE")
            else:
                try:
                    with open(args[0], encoding="utf-8") as f:
                        self.run_sql(f.read())
                except OSError as e:
                    self.print(f"Error: {e}")
        else:
            self.print(f"unknown command {cmd}; try .help")
        return True

    def loop(self, stdin=sys.stdin, interactive=True) -> None:
        buf = []
        while True:
            if interactive:
                self.out.write("picodb> " if not buf else "   ...> ")
                self.out.flush()
            line = stdin.readline()
            if not line:
                break
            stripped = line.strip()
            if not buf and stripped.startswith("."):
                if not self.meta(stripped):
                    break
                continue
            buf.append(line)
            if stripped.endswith(";"):
                self.run_sql("".join(buf))
                buf = []
        if "".join(buf).strip():
            self.run_sql("".join(buf))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="picodb", description="PicoDB interactive shell")
    ap.add_argument("database", nargs="?", default="picodb.db")
    ap.add_argument("-c", "--command", help="execute SQL and exit")
    args = ap.parse_args(argv)
    with Database(args.database) as db:
        shell = Shell(db)
        if args.command:
            shell.run_sql(args.command)
            return 0
        interactive = sys.stdin.isatty()
        if interactive:
            print(f"PicoDB {__version__} — {args.database}. Type .help for help.")
        shell.loop(interactive=interactive)
    return 0
