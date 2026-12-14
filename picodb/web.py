"""Browser UI for PicoDB:  python -m picodb.web [database-file] [--port 8000]

A small local web server (standard library only) with a SQL editor, a results
table, the query plan drawn as a tree, and the list of tables. It talks to the
same engine as the shell, so everything you do here is saved to the file.
"""

import argparse
import json
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .btree import BTree
from .database import Database
from .errors import PicoDBError
from .parser import parse
from . import sqlast as ast

MAX_ROWS = 1000

SAMPLE_DATA = """
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS customers;
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT, email TEXT UNIQUE);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, amount REAL, status TEXT);
CREATE INDEX idx_orders_amount ON orders (amount);
INSERT INTO customers VALUES
  (1, 'Asha', 'Bengaluru', 'asha@example.com'), (2, 'Rahul', 'Pune', 'rahul@example.com'),
  (3, 'Meera', 'Bengaluru', 'meera@example.com'), (4, 'Vikram', 'Delhi', NULL),
  (5, 'Sana', 'Chennai', 'sana@example.com'), (6, 'Arjun', 'Hyderabad', 'arjun@example.com');
INSERT INTO orders VALUES
  (1, 1, 1200.0, 'paid'), (2, 1, 350.5, 'paid'), (3, 2, 999.0, 'refunded'),
  (4, 3, 75.0, 'paid'), (5, 3, 4200.0, 'pending'), (6, 4, 15.0, 'paid'),
  (7, 2, 640.0, 'paid'), (8, 1, NULL, 'pending'), (9, 5, 2300.0, 'paid'),
  (10, 6, 480.0, 'paid'), (11, 6, 125.0, 'refunded'), (12, 5, 60.0, 'paid');
"""


class App:
    def __init__(self, path: str):
        self.db = Database(path)
        self.path = path
        self.lock = threading.Lock()

    def query(self, sql: str) -> dict:
        with self.lock:
            t0 = time.perf_counter()
            try:
                res = self.db.execute(sql)
            except PicoDBError as e:
                return {"error": str(e)}
            ms = (time.perf_counter() - t0) * 1000
            out = {
                "columns": res.columns,
                "rows": [list(r) for r in res.rows[:MAX_ROWS]],
                "total": len(res.rows),
                "message": res.message,
                "ms": round(ms, 2),
                "plan": self._plan(sql),
            }
            return out

    def _plan(self, sql: str):
        """EXPLAIN output for a single SELECT/UPDATE/DELETE, else None."""
        try:
            stmts = parse(sql)
        except PicoDBError:
            return None
        if len(stmts) != 1 or not isinstance(stmts[0], (ast.Select, ast.Update, ast.Delete)):
            return None
        try:
            return [r[0] for r in self.db.execute("EXPLAIN " + sql).rows]
        except PicoDBError:
            return None

    def tables(self) -> list:
        with self.lock:
            out = []
            for name in self.db.tables():
                t = self.db.catalog.table(name)
                stats = BTree(self.db.pager, t.root).stats()
                out.append({
                    "name": name,
                    "columns": [{"name": c.name, "type": c.type, "pk": c.primary_key} for c in t.columns],
                    "indexes": [ix.name for ix in self.db.catalog.indexes_on(name) if not ix.auto],
                    "rows": stats["entries"],
                    "height": stats["height"],
                    "pages": stats["leaf_pages"] + stats["internal_pages"],
                })
            return out

    def load_sample(self) -> dict:
        with self.lock:
            if self.db.in_transaction:
                return {"error": "finish the open transaction first (COMMIT or ROLLBACK)"}
            try:
                self.db.execute(SAMPLE_DATA)
            except PicoDBError as e:
                return {"error": str(e)}
        return {"message": "Loaded sample tables: customers, orders"}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, code, body, ctype):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj), "application/json; charset=utf-8")

        def do_GET(self):
            if self.path == "/":
                self._send(200, PAGE.replace("{{DB}}", app.path), "text/html; charset=utf-8")
            elif self.path == "/api/tables":
                self._json(app.tables())
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._json({"error": "invalid JSON"}, 400)
            if self.path == "/api/query":
                self._json(app.query(str(body.get("sql", ""))))
            elif self.path == "/api/sample":
                self._json(app.load_sample())
            else:
                self._json({"error": "not found"}, 404)

    return Handler


PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PicoDB Studio</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cg transform='translate(0 6)' stroke='%230E1014' stroke-width='1.2' stroke-linejoin='round'%3E%3Cpath d='M32.0 1.5 L42.8 7.8 L32.0 14.0 L21.2 7.8ZM21.2 7.8 L32.0 14.0 L21.2 20.2 L10.3 14.0ZM42.8 7.8 L53.7 14.0 L42.8 20.2 L32.0 14.0Z' fill='%235A6476'/%3E%3Cpath d='M32.0 14.0 L42.8 20.2 L32.0 26.5 L21.2 20.2Z' fill='%23F5B942'/%3E%3Cpath d='M10.3 26.5 L21.2 32.8 L21.2 45.2 L10.3 39.0ZM10.3 14.0 L21.2 20.2 L21.2 32.8 L10.3 26.5ZM21.2 32.8 L32.0 39.0 L32.0 51.5 L21.2 45.2Z' fill='%232F3542'/%3E%3Cpath d='M21.2 20.2 L32.0 26.5 L32.0 39.0 L21.2 32.8Z' fill='%23C98F1E'/%3E%3Cpath d='M53.7 26.5 L42.8 32.8 L42.8 45.2 L53.7 39.0ZM53.7 14.0 L42.8 20.2 L42.8 32.8 L53.7 26.5ZM42.8 32.8 L32.0 39.0 L32.0 51.5 L42.8 45.2Z' fill='%23434B5B'/%3E%3Cpath d='M42.8 20.2 L32.0 26.5 L32.0 39.0 L42.8 32.8Z' fill='%23E0A532'/%3E%3C/g%3E%3C/svg%3E">
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --panel2: #1d212a; --line: #2a2f3a;
    --text: #e6e8ee; --muted: #8b93a7; --accent: #f5b942; --accent2: #6cc6ff;
    --ok: #57d19a; --err: #ff6b6b;
    --mono: ui-monospace, "Cascadia Code", Consolas, "SF Mono", Menlo, monospace;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 14px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  header { display: flex; align-items: center; gap: 12px; padding: 12px 20px;
           border-bottom: 1px solid var(--line); background: var(--panel); }
  .logo { font-weight: 700; font-size: 17px; letter-spacing: .2px; display: flex; align-items: center; gap: 8px; }
  .logo span { color: var(--accent); }
  .file { color: var(--muted); font-family: var(--mono); font-size: 12px;
          padding: 3px 8px; border: 1px solid var(--line); border-radius: 6px; }
  .spacer { flex: 1; }
  button { font: inherit; cursor: pointer; border-radius: 7px; border: 1px solid var(--line);
           background: var(--panel2); color: var(--text); padding: 7px 12px; }
  button:hover { border-color: #3a4150; }
  button.primary { background: var(--accent); color: #1a1405; border-color: var(--accent); font-weight: 600; }
  button.primary:hover { filter: brightness(1.07); }
  main { display: grid; grid-template-columns: 260px 1fr; min-height: calc(100vh - 55px); }
  aside { border-right: 1px solid var(--line); padding: 16px; background: var(--panel); overflow: auto; }
  aside h3 { margin: 0 0 10px; font-size: 11px; text-transform: uppercase; letter-spacing: .8px; color: var(--muted); }
  .table-card { border: 1px solid var(--line); border-radius: 8px; padding: 10px; margin-bottom: 10px;
                background: var(--panel2); cursor: pointer; }
  .table-card:hover { border-color: var(--accent); }
  .table-card .name { font-weight: 600; font-family: var(--mono); }
  .table-card .meta { color: var(--muted); font-size: 12px; margin: 2px 0 6px; }
  .col { font-family: var(--mono); font-size: 12px; color: #c4c9d6; display: flex; justify-content: space-between; }
  .col .t { color: var(--muted); }
  .col.pk .n::after { content: " \2605"; color: var(--accent); }
  .empty { color: var(--muted); font-size: 13px; }
  section.work { padding: 18px 22px; overflow: auto; }
  .editor-wrap { border: 1px solid var(--line); border-radius: 10px; background: var(--panel); overflow: hidden; }
  textarea { width: 100%; min-height: 130px; resize: vertical; border: 0; outline: none; padding: 14px 16px;
             background: transparent; color: var(--text); font: 14px/1.55 var(--mono); }
  .bar { display: flex; gap: 8px; align-items: center; padding: 8px 10px; border-top: 1px solid var(--line);
         background: var(--panel2); flex-wrap: wrap; }
  .hint { color: var(--muted); font-size: 12px; }
  .chips { display: flex; gap: 6px; flex-wrap: wrap; margin: 14px 0 4px; }
  .chip { font-size: 12px; padding: 5px 10px; border-radius: 999px; }
  .status { margin: 16px 0 8px; font-size: 13px; color: var(--muted); min-height: 20px; }
  .status.ok b { color: var(--ok); } .status.err { color: var(--err); font-family: var(--mono); }
  .grid { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr); gap: 16px; }
  @media (max-width: 1100px) { .grid { grid-template-columns: 1fr; } main { grid-template-columns: 1fr; }
                               aside { border-right: 0; border-bottom: 1px solid var(--line); } }
  .card { border: 1px solid var(--line); border-radius: 10px; background: var(--panel); overflow: hidden; }
  .card h4 { margin: 0; padding: 10px 14px; font-size: 12px; text-transform: uppercase; letter-spacing: .8px;
             color: var(--muted); border-bottom: 1px solid var(--line); background: var(--panel2); }
  .results { overflow: auto; max-height: 60vh; }
  table { border-collapse: collapse; width: 100%; font-family: var(--mono); font-size: 13px; }
  th, td { text-align: left; padding: 7px 12px; border-bottom: 1px solid var(--line); white-space: nowrap; }
  th { position: sticky; top: 0; background: var(--panel2); color: var(--accent2); font-weight: 600; }
  tr:hover td { background: #1b1f27; }
  td.null { color: var(--muted); font-style: italic; }
  td.num { color: #ffd38a; }
  .plan { padding: 14px; }
  .node { position: relative; margin-left: calc(var(--d) * 22px); margin-bottom: 8px; padding: 8px 10px;
          border: 1px solid var(--line); border-left: 3px solid var(--c); border-radius: 7px; background: var(--panel2);
          font-family: var(--mono); font-size: 12.5px; animation: pop .25s ease both; animation-delay: calc(var(--i) * 60ms); }
  .node b { color: var(--c); font-weight: 700; }
  .node .rest { color: #c4c9d6; word-break: break-word; }
  @keyframes pop { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
  .legend { color: var(--muted); font-size: 12px; padding: 0 14px 14px; }
  .placeholder { padding: 22px; color: var(--muted); text-align: center; font-size: 13px; }
</style>
</head>
<body>
<header>
  <div class="logo"><svg width="26" height="26" viewBox="0 0 64 64" aria-hidden="true"><g transform="translate(0 6)" stroke="#0E1014" stroke-width="1.2" stroke-linejoin="round"><path d="M32.0 1.5 L42.8 7.8 L32.0 14.0 L21.2 7.8ZM21.2 7.8 L32.0 14.0 L21.2 20.2 L10.3 14.0ZM42.8 7.8 L53.7 14.0 L42.8 20.2 L32.0 14.0Z" fill="#5A6476"/><path d="M32.0 14.0 L42.8 20.2 L32.0 26.5 L21.2 20.2Z" fill="#F5B942"/><path d="M10.3 26.5 L21.2 32.8 L21.2 45.2 L10.3 39.0ZM10.3 14.0 L21.2 20.2 L21.2 32.8 L10.3 26.5ZM21.2 32.8 L32.0 39.0 L32.0 51.5 L21.2 45.2Z" fill="#2F3542"/><path d="M21.2 20.2 L32.0 26.5 L32.0 39.0 L21.2 32.8Z" fill="#C98F1E"/><path d="M53.7 26.5 L42.8 32.8 L42.8 45.2 L53.7 39.0ZM53.7 14.0 L42.8 20.2 L42.8 32.8 L53.7 26.5ZM42.8 32.8 L32.0 39.0 L32.0 51.5 L42.8 45.2Z" fill="#434B5B"/><path d="M42.8 20.2 L32.0 26.5 L32.0 39.0 L42.8 32.8Z" fill="#E0A532"/></g></svg><div>Pico<span>DB</span> Studio</div></div>
  <div class="file">{{DB}}</div>
  <div class="spacer"></div>
  <button id="sample">Load sample data</button>
</header>
<main>
  <aside>
    <h3>Tables</h3>
    <div id="tables"><div class="empty">Loading…</div></div>
  </aside>
  <section class="work">
    <div class="editor-wrap">
      <textarea id="sql" spellcheck="false">SELECT name, city FROM customers ORDER BY name;</textarea>
      <div class="bar">
        <button class="primary" id="run">&#9654; Run</button>
        <span class="hint">Ctrl + Enter to run &middot; separate statements with ;</span>
      </div>
    </div>
    <div class="chips" id="chips"></div>
    <div class="status" id="status"></div>
    <div class="grid">
      <div class="card"><h4>Results</h4><div class="results" id="results">
        <div class="placeholder">Run a query to see results here.</div></div></div>
      <div class="card"><h4>Query plan</h4><div id="plan">
        <div class="placeholder">SELECT, UPDATE and DELETE queries show how the engine runs them.</div></div></div>
    </div>
  </section>
</main>
<script>
const EXAMPLES = [
  ["All customers", "SELECT * FROM customers;"],
  ["Spend per customer (JOIN)", "SELECT c.name, COUNT(o.id) AS orders, SUM(o.amount) AS spent\nFROM customers c LEFT JOIN orders o ON o.customer_id = c.id AND o.status = 'paid'\nGROUP BY c.name ORDER BY spent DESC;"],
  ["Index range scan", "SELECT id, amount, status FROM orders WHERE amount BETWEEN 100 AND 1500 ORDER BY amount;"],
  ["Revenue by city", "SELECT c.city, SUM(o.amount) AS revenue FROM orders o\nJOIN customers c ON c.id = o.customer_id\nWHERE o.status = 'paid' GROUP BY c.city ORDER BY revenue DESC;"],
  ["Constraint check", "INSERT INTO customers VALUES (99, 'Copycat', 'Mumbai', 'asha@example.com');"],
  ["Undo with ROLLBACK", "BEGIN; DELETE FROM orders; ROLLBACK; SELECT COUNT(*) AS still_there FROM orders;"],
];
const COLORS = { Scan: "#6cc6ff", Join: "#c792ea", Filter: "#f5b942", Having: "#f5b942",
                 Aggregate: "#57d19a", Project: "#8b93a7", Sort: "#ff9e64", Limit: "#ff9e64", SingleRow: "#8b93a7" };
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

async function api(path, body) {
  const opts = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, opts);
  return r.json();
}

async function loadTables() {
  const tables = await api("/api/tables");
  const box = $("tables");
  if (!tables.length) { box.innerHTML = '<div class="empty">No tables yet. Click <b>Load sample data</b> or run a CREATE TABLE.</div>'; return; }
  box.innerHTML = tables.map((t) => `
    <div class="table-card" data-name="${esc(t.name)}">
      <div class="name">${esc(t.name)}</div>
      <div class="meta">${t.rows} rows &middot; B+tree height ${t.height} &middot; ${t.pages} page${t.pages === 1 ? "" : "s"}</div>
      ${t.columns.map((c) => `<div class="col ${c.pk ? "pk" : ""}"><span class="n">${esc(c.name)}</span><span class="t">${esc(c.type)}</span></div>`).join("")}
      ${t.indexes.length ? `<div class="meta" style="margin-top:6px">indexes: ${t.indexes.map(esc).join(", ")}</div>` : ""}
    </div>`).join("");
  box.querySelectorAll(".table-card").forEach((el) => el.onclick = () => {
    $("sql").value = `SELECT * FROM ${el.dataset.name} LIMIT 50;`; run();
  });
}

function renderResults(res) {
  const box = $("results");
  if (!res.columns || !res.columns.length) {
    box.innerHTML = `<div class="placeholder">${esc(res.message || "Done.")}</div>`; return;
  }
  const head = res.columns.map((c) => `<th>${esc(c)}</th>`).join("");
  const body = res.rows.map((r) => "<tr>" + r.map((v) =>
    v === null ? '<td class="null">NULL</td>'
      : typeof v === "number" ? `<td class="num">${esc(v)}</td>` : `<td>${esc(v)}</td>`).join("") + "</tr>").join("");
  box.innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

function renderPlan(plan) {
  const box = $("plan");
  if (!plan) { box.innerHTML = '<div class="placeholder">No plan for this statement.</div>'; return; }
  box.innerHTML = '<div class="plan">' + plan.map((line, i) => {
    const depth = Math.max(0, Math.floor((line.length - line.trimStart().length) / 2));
    const text = line.trim().replace(/^-> /, "");
    const op = text.split(" ")[0];
    const key = Object.keys(COLORS).find((k) => op.includes(k)) || "Project";
    const rest = text.slice(op.length);
    return `<div class="node" style="--d:${depth};--i:${i};--c:${COLORS[key]}"><b>${esc(op)}</b><span class="rest">${esc(rest)}</span></div>`;
  }).join("") + '</div><div class="legend">Read bottom-up: rows flow from the scan at the bottom to the result at the top.</div>';
}

async function run() {
  const sql = $("sql").value.trim();
  if (!sql) return;
  $("status").className = "status"; $("status").textContent = "Running…";
  const res = await api("/api/query", { sql });
  if (res.error) {
    $("status").className = "status err"; $("status").textContent = "Error: " + res.error;
    return;
  }
  const n = res.total;
  const what = res.columns && res.columns.length ? `${n} row${n === 1 ? "" : "s"}` : (res.message || "done");
  const capped = n > res.rows.length ? ` (showing first ${res.rows.length})` : "";
  $("status").className = "status ok";
  $("status").innerHTML = `<b>&#10003;</b> ${esc(what)}${capped} in ${res.ms} ms`;
  renderResults(res); renderPlan(res.plan); loadTables();
}

$("chips").innerHTML = EXAMPLES.map(([label], i) => `<button class="chip" data-i="${i}">${esc(label)}</button>`).join("");
$("chips").querySelectorAll(".chip").forEach((b) => b.onclick = () => { $("sql").value = EXAMPLES[b.dataset.i][1]; run(); });
$("run").onclick = run;
$("sql").addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); run(); } });
$("sample").onclick = async () => {
  const r = await api("/api/sample", {});
  $("status").className = r.error ? "status err" : "status ok";
  $("status").innerHTML = r.error ? esc("Error: " + r.error) : `<b>&#10003;</b> ${esc(r.message)}`;
  loadTables();
};
loadTables();
</script>
</body>
</html>
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="picodb.web", description="PicoDB Studio (browser UI)")
    ap.add_argument("database", nargs="?", default="picodb.db")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = ap.parse_args(argv)

    app = App(args.database)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app))
    url = f"http://127.0.0.1:{args.port}/"
    print(f"PicoDB Studio running at {url}  (database: {args.database})")
    print("Press Ctrl+C to stop.")
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
        app.db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
