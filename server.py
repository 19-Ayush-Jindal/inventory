#!/usr/bin/env python3
"""Godown stock & dues - local server.

Runs only on this computer (127.0.0.1). All data is kept in godown.db,
an SQLite database in this folder, in these tables:

  products    one row per product (rates, opening stock, low-stock alert)
  parties     suppliers and customers (old balance, phone, place)
  bills       purchase and sale bills (date, party, totals, paid now)
  bill_items  the lines of each bill (product, qty, rate, amount)
  payments    money received from customers or paid to suppliers

and two views you can open in any SQLite tool:

  stock_summary  current stock of every product
  party_dues     what each customer owes you / you owe each supplier

The database remembers its schema version (PRAGMA user_version). When a
newer version of this file needs a different layout, it upgrades the
database automatically on start, after saving a full copy in backups/.
A copy is also saved in backups/ each day you start the app.
"""
import json
import os
import re
import sqlite3
import sys
import threading
import time
import webbrowser
from datetime import date, datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "godown.db")
BACKUPS = os.path.join(HERE, "backups")
PORT = 8765
SCHEMA_VERSION = 1
COLS = ("products", "parties", "bills", "pays")
ID_RE = re.compile(r"^[A-Za-z0-9_\-.:~@+]{1,100}$")
lock = threading.RLock()
STATE = {"boot": str(int(time.time())), "rev": 0}


# ---------------------------------------------------------------- database

def connect():
    con = sqlite3.connect(DB, timeout=15)
    con.row_factory = sqlite3.Row
    con.isolation_level = None  # we issue BEGIN/COMMIT ourselves
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


SCHEMA_V1 = [
    """CREATE TABLE products(
        id              TEXT PRIMARY KEY,
        name            TEXT NOT NULL,
        unit            TEXT NOT NULL DEFAULT '',
        purchase_rate   REAL NOT NULL DEFAULT 0 CHECK (purchase_rate >= 0),
        sale_rate       REAL NOT NULL DEFAULT 0 CHECK (sale_rate >= 0),
        opening_stock   REAL NOT NULL DEFAULT 0,
        low_stock_alert REAL,
        created_at      INTEGER,
        updated_at      INTEGER,
        extra           TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE parties(
        id              TEXT PRIMARY KEY,
        type            TEXT NOT NULL CHECK (type IN ('supplier','customer')),
        name            TEXT NOT NULL,
        phone           TEXT NOT NULL DEFAULT '',
        place           TEXT NOT NULL DEFAULT '',
        opening_balance REAL NOT NULL DEFAULT 0,
        created_at      INTEGER,
        updated_at      INTEGER,
        extra           TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE bills(
        id           TEXT PRIMARY KEY,
        type         TEXT NOT NULL CHECK (type IN ('purchase','sale')),
        bill_no      TEXT NOT NULL DEFAULT '',
        bill_date    TEXT NOT NULL CHECK (bill_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        party_id     TEXT NOT NULL REFERENCES parties(id) ON DELETE RESTRICT,
        total        REAL NOT NULL DEFAULT 0,
        paid_now     REAL NOT NULL DEFAULT 0 CHECK (paid_now >= 0),
        payment_mode TEXT NOT NULL DEFAULT '',
        note         TEXT NOT NULL DEFAULT '',
        created_at   INTEGER,
        updated_at   INTEGER,
        extra        TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE bill_items(
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        bill_id    TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
        line_no    INTEGER NOT NULL,
        product_id TEXT NOT NULL REFERENCES products(id) ON DELETE RESTRICT,
        qty        REAL NOT NULL CHECK (qty > 0),
        rate       REAL NOT NULL DEFAULT 0 CHECK (rate >= 0),
        amount     REAL NOT NULL DEFAULT 0,
        extra      TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE payments(
        id         TEXT PRIMARY KEY,
        party_id   TEXT NOT NULL REFERENCES parties(id) ON DELETE RESTRICT,
        pay_date   TEXT NOT NULL CHECK (pay_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        amount     REAL NOT NULL CHECK (amount > 0),
        mode       TEXT NOT NULL DEFAULT '',
        note       TEXT NOT NULL DEFAULT '',
        created_at INTEGER,
        updated_at INTEGER,
        extra      TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX idx_bills_date ON bills(bill_date)",
    "CREATE INDEX idx_bills_party ON bills(party_id)",
    "CREATE INDEX idx_items_bill ON bill_items(bill_id, line_no)",
    "CREATE INDEX idx_items_product ON bill_items(product_id)",
    "CREATE INDEX idx_payments_party ON payments(party_id)",
    "CREATE INDEX idx_payments_date ON payments(pay_date)",
    """CREATE VIEW stock_summary AS
        SELECT p.id, p.name, p.unit, p.opening_stock,
               COALESCE(SUM(CASE WHEN b.type='purchase' THEN i.qty END), 0) AS purchased,
               COALESCE(SUM(CASE WHEN b.type='sale' THEN i.qty END), 0) AS sold,
               p.opening_stock
                 + COALESCE(SUM(CASE WHEN b.type='purchase' THEN i.qty END), 0)
                 - COALESCE(SUM(CASE WHEN b.type='sale' THEN i.qty END), 0) AS in_stock,
               p.low_stock_alert
        FROM products p
        LEFT JOIN bill_items i ON i.product_id = p.id
        LEFT JOIN bills b ON b.id = i.bill_id
        GROUP BY p.id""",
    """CREATE VIEW party_dues AS
        SELECT pa.id, pa.type, pa.name, pa.phone, pa.opening_balance,
               COALESCE((SELECT SUM(total) FROM bills WHERE party_id = pa.id), 0) AS billed,
               COALESCE((SELECT SUM(paid_now) FROM bills WHERE party_id = pa.id), 0)
                 + COALESCE((SELECT SUM(amount) FROM payments WHERE party_id = pa.id), 0) AS paid,
               pa.opening_balance
                 + COALESCE((SELECT SUM(total) FROM bills WHERE party_id = pa.id), 0)
                 - COALESCE((SELECT SUM(paid_now) FROM bills WHERE party_id = pa.id), 0)
                 - COALESCE((SELECT SUM(amount) FROM payments WHERE party_id = pa.id), 0) AS due
        FROM parties pa""",
]


# ------------------------------------------------- app records <-> table rows

def num(v, default=0.0):
    if v is None or v == "":
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def intval(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def text(v):
    return "" if v is None else str(v)


def extras(d, known):
    return json.dumps({k: v for k, v in d.items() if k not in known}, ensure_ascii=False)


def valid_date(v):
    v = text(v)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        raise ValueError("A date is missing or not in YYYY-MM-DD form.")
    return v


P_KNOWN = {"name", "unit", "cost", "price", "opening", "low", "createdAt", "updatedAt"}
PA_KNOWN = {"type", "name", "phone", "place", "opening", "createdAt", "updatedAt"}
B_KNOWN = {"type", "date", "pid", "no", "note", "items", "total", "paidNow", "mode", "createdAt", "updatedAt"}
I_KNOWN = {"pid", "qty", "rate"}
Y_KNOWN = {"date", "pid", "amount", "mode", "note", "createdAt", "updatedAt"}


def save_product(con, pid, d):
    name = text(d.get("name")).strip()
    if not name:
        raise ValueError("Product name is required.")
    low = d.get("low")
    con.execute(
        """INSERT INTO products(id,name,unit,purchase_rate,sale_rate,opening_stock,low_stock_alert,created_at,updated_at,extra)
           VALUES(?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name,unit=excluded.unit,purchase_rate=excluded.purchase_rate,
             sale_rate=excluded.sale_rate,opening_stock=excluded.opening_stock,low_stock_alert=excluded.low_stock_alert,
             created_at=excluded.created_at,updated_at=excluded.updated_at,extra=excluded.extra""",
        (pid, name, text(d.get("unit")), max(num(d.get("cost")), 0), max(num(d.get("price")), 0), num(d.get("opening")),
         None if low in (None, "") else num(low), intval(d.get("createdAt")), intval(d.get("updatedAt")), extras(d, P_KNOWN)))


def save_party(con, pid, d):
    name = text(d.get("name")).strip()
    if not name:
        raise ValueError("Name is required.")
    typ = d.get("type")
    if typ not in ("supplier", "customer"):
        raise ValueError("Type must be supplier or customer.")
    con.execute(
        """INSERT INTO parties(id,type,name,phone,place,opening_balance,created_at,updated_at,extra)
           VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET type=excluded.type,name=excluded.name,phone=excluded.phone,place=excluded.place,
             opening_balance=excluded.opening_balance,created_at=excluded.created_at,updated_at=excluded.updated_at,extra=excluded.extra""",
        (pid, typ, name, text(d.get("phone")), text(d.get("place")), num(d.get("opening")),
         intval(d.get("createdAt")), intval(d.get("updatedAt")), extras(d, PA_KNOWN)))


def save_bill(con, bid, d):
    typ = d.get("type")
    if typ not in ("purchase", "sale"):
        raise ValueError("Bill type must be purchase or sale.")
    items = d.get("items") or []
    if not isinstance(items, list) or not items:
        raise ValueError("A bill needs at least one item.")
    con.execute(
        """INSERT INTO bills(id,type,bill_no,bill_date,party_id,total,paid_now,payment_mode,note,created_at,updated_at,extra)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET type=excluded.type,bill_no=excluded.bill_no,bill_date=excluded.bill_date,
             party_id=excluded.party_id,total=excluded.total,paid_now=excluded.paid_now,payment_mode=excluded.payment_mode,
             note=excluded.note,created_at=excluded.created_at,updated_at=excluded.updated_at,extra=excluded.extra""",
        (bid, typ, text(d.get("no")), valid_date(d.get("date")), text(d.get("pid")), num(d.get("total")),
         max(num(d.get("paidNow")), 0), text(d.get("mode")), text(d.get("note")),
         intval(d.get("createdAt")), intval(d.get("updatedAt")), extras(d, B_KNOWN)))
    con.execute("DELETE FROM bill_items WHERE bill_id=?", (bid,))
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise ValueError("Bad bill item.")
        q, r = num(it.get("qty")), max(num(it.get("rate")), 0)
        if q <= 0:
            raise ValueError("Every item needs a quantity above zero.")
        con.execute("INSERT INTO bill_items(bill_id,line_no,product_id,qty,rate,amount,extra) VALUES(?,?,?,?,?,?,?)",
                    (bid, n, text(it.get("pid")), q, r, round(q * r, 2), extras(it, I_KNOWN)))


def save_payment(con, yid, d):
    amount = num(d.get("amount"))
    if amount <= 0:
        raise ValueError("Payment amount must be above zero.")
    con.execute(
        """INSERT INTO payments(id,party_id,pay_date,amount,mode,note,created_at,updated_at,extra)
           VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET party_id=excluded.party_id,pay_date=excluded.pay_date,amount=excluded.amount,
             mode=excluded.mode,note=excluded.note,created_at=excluded.created_at,updated_at=excluded.updated_at,extra=excluded.extra""",
        (yid, text(d.get("pid")), valid_date(d.get("date")), amount, text(d.get("mode")), text(d.get("note")),
         intval(d.get("createdAt")), intval(d.get("updatedAt")), extras(d, Y_KNOWN)))


SAVE = {"products": save_product, "parties": save_party, "bills": save_bill, "pays": save_payment}
TABLE = {"products": "products", "parties": "parties", "bills": "bills", "pays": "payments"}


def with_extra(row, d):
    out = json.loads(row["extra"] or "{}")
    out.update(d)
    return out


def read_all(con):
    out = {c: {} for c in COLS}
    for r in con.execute("SELECT * FROM products"):
        out["products"][r["id"]] = with_extra(r, {
            "name": r["name"], "unit": r["unit"], "cost": r["purchase_rate"], "price": r["sale_rate"],
            "opening": r["opening_stock"], "low": "" if r["low_stock_alert"] is None else r["low_stock_alert"],
            "createdAt": r["created_at"], "updatedAt": r["updated_at"]})
    for r in con.execute("SELECT * FROM parties"):
        out["parties"][r["id"]] = with_extra(r, {
            "type": r["type"], "name": r["name"], "phone": r["phone"], "place": r["place"],
            "opening": r["opening_balance"], "createdAt": r["created_at"], "updatedAt": r["updated_at"]})
    items = {}
    for r in con.execute("SELECT * FROM bill_items ORDER BY bill_id, line_no"):
        items.setdefault(r["bill_id"], []).append(with_extra(r, {"pid": r["product_id"], "qty": r["qty"], "rate": r["rate"]}))
    for r in con.execute("SELECT * FROM bills"):
        out["bills"][r["id"]] = with_extra(r, {
            "type": r["type"], "date": r["bill_date"], "pid": r["party_id"], "no": r["bill_no"], "note": r["note"],
            "items": items.get(r["id"], []), "total": r["total"], "paidNow": r["paid_now"], "mode": r["payment_mode"],
            "createdAt": r["created_at"], "updatedAt": r["updated_at"]})
    for r in con.execute("SELECT * FROM payments"):
        out["pays"][r["id"]] = with_extra(r, {
            "date": r["pay_date"], "pid": r["party_id"], "amount": r["amount"], "mode": r["mode"], "note": r["note"],
            "createdAt": r["created_at"], "updatedAt": r["updated_at"]})
    return out


# ------------------------------------------------------------- migrations

def migrate_v1(con):
    """Create the tables. If the database is from the first version of the app
    (one 'records' table holding JSON), move every entry into the new tables."""
    for stmt in SCHEMA_V1:
        con.execute(stmt)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
        return
    old = {c: {} for c in COLS}
    for r in con.execute("SELECT col, id, data FROM records"):
        if r["col"] in old:
            try:
                old[r["col"]][r["id"]] = json.loads(r["data"])
            except ValueError:
                print("  skipped an unreadable entry:", r["col"], r["id"])
    for pid, d in old["products"].items():
        if not text(d.get("name")).strip():
            d["name"] = "Unnamed product " + pid[:6]
        save_product(con, pid, d)
    for pid, d in old["parties"].items():
        if not text(d.get("name")).strip():
            d["name"] = "Unnamed " + pid[:6]
        if d.get("type") not in ("supplier", "customer"):
            d["type"] = "customer"
        save_party(con, pid, d)

    def need_party(pid, typ):
        if pid and pid not in old["parties"]:
            old["parties"][pid] = {"type": typ, "name": "Unknown " + typ + " (" + pid[:6] + ")"}
            save_party(con, pid, old["parties"][pid])
            print("  restored a missing", typ, pid)

    def need_product(pid):
        if pid and pid not in old["products"]:
            old["products"][pid] = {"name": "Unknown product (" + pid[:6] + ")"}
            save_product(con, pid, old["products"][pid])
            print("  restored a missing product", pid)

    for bid, d in old["bills"].items():
        typ = d.get("type") if d.get("type") in ("purchase", "sale") else "sale"
        d["type"] = typ
        d["pid"] = text(d.get("pid")) or "unknown-party"
        need_party(d["pid"], "supplier" if typ == "purchase" else "customer")
        d["items"] = [i for i in (d.get("items") or []) if isinstance(i, dict) and num(i.get("qty")) > 0]
        if not d["items"]:
            print("  skipped a bill with no items:", bid)
            continue
        for it in d["items"]:
            it["pid"] = text(it.get("pid")) or "unknown-product"
            need_product(it["pid"])
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text(d.get("date"))):
            d["date"] = date.today().isoformat()
        save_bill(con, bid, d)
    for yid, d in old["pays"].items():
        if num(d.get("amount")) <= 0:
            print("  skipped a payment with no amount:", yid)
            continue
        d["pid"] = text(d.get("pid")) or "unknown-party"
        need_party(d["pid"], "customer")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text(d.get("date"))):
            d["date"] = date.today().isoformat()
        save_payment(con, yid, d)
    con.execute("DROP TABLE records")
    print("  moved %d products, %d parties, %d bills, %d payments into the new tables" % (
        len(old["products"]), len(old["parties"]), len(old["bills"]), len(old["pays"])))


MIGRATIONS = {1: migrate_v1}  # future versions: 2: migrate_v2, ...


def backup_to(path):
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(path)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()


def upgrade():
    con = connect()
    version = con.execute("PRAGMA user_version").fetchone()[0]
    has_tables = con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0] > 0
    con.close()
    if version > SCHEMA_VERSION:
        print("This godown.db was made by a newer version of the app. Please use the newer server.py.")
        sys.exit(1)
    if version == SCHEMA_VERSION:
        return
    if has_tables:
        os.makedirs(BACKUPS, exist_ok=True)
        safe = os.path.join(BACKUPS, "godown-before-upgrade-v%d-%s.db" % (version, datetime.now().strftime("%Y%m%d-%H%M%S")))
        backup_to(safe)
        print("Upgrading the database. A full copy was saved first:")
        print("  " + safe)
    con = connect()
    try:
        con.execute("BEGIN IMMEDIATE")
        for v in range(version + 1, SCHEMA_VERSION + 1):
            MIGRATIONS[v](con)
            con.execute("PRAGMA user_version=%d" % v)
        problems = con.execute("PRAGMA foreign_key_check").fetchall()
        if problems:
            raise RuntimeError("links between entries are broken: %r" % [tuple(p) for p in problems[:5]])
        con.execute("COMMIT")
    except Exception as e:
        con.execute("ROLLBACK")
        con.close()
        print("The upgrade failed and nothing was changed:", e)
        sys.exit(1)
    con.close()
    if has_tables:
        print("Upgrade finished. The database is now at version %d." % SCHEMA_VERSION)


def daily_backup():
    if not os.path.exists(DB):
        return
    os.makedirs(BACKUPS, exist_ok=True)
    target = os.path.join(BACKUPS, "godown-%s.db" % date.today().isoformat())
    if not os.path.exists(target):
        backup_to(target)
    # keep the last 14 days, plus the first copy of each of the last 12 months
    daily = sorted(f for f in os.listdir(BACKUPS) if re.fullmatch(r"godown-\d{4}-\d{2}-\d{2}\.db", f))
    keep = set(daily[-14:])
    months = {}
    for f in daily:
        months.setdefault(f[7:14], f)
    keep.update(sorted(months.values())[-12:])
    for f in daily:
        if f not in keep:
            os.remove(os.path.join(BACKUPS, f))


# ------------------------------------------------------------------ server

def rev():
    return "%s-%d" % (STATE["boot"], STATE["rev"])


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, obj=None, body=None, ctype="application/json", extra=None):
        if body is None:
            body = json.dumps(obj if obj is not None else {}, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def same_origin(self):
        origin = self.headers.get("Origin")
        return origin in (None, "http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT)

    def target(self):
        m = re.fullmatch(r"/api/([a-z]+)/([^/]+)", self.path)
        if not m or m.group(1) not in COLS or not ID_RE.match(m.group(2)):
            return None
        return m.group(1), m.group(2)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                return self.send(200, body=f.read(), ctype="text/html; charset=utf-8")
        if self.path == "/api/version":
            return self.send(200, {"rev": rev(), "schema": SCHEMA_VERSION})
        if self.path in ("/api/data", "/api/backup"):
            with lock:
                con = connect()
                data, r = read_all(con), rev()
                con.close()
            if self.path == "/api/data":
                return self.send(200, {"rev": r, "data": data})
            name = "godown-backup-%s.json" % date.today().isoformat()
            return self.send(200, body=json.dumps(data, indent=1, ensure_ascii=False).encode("utf-8"),
                             extra={"Content-Disposition": 'attachment; filename="%s"' % name})
        self.send(404, {"error": "not found"})

    def write(self, fn):
        t = self.target()
        if not t or not self.same_origin():
            return self.send(400, {"error": "Bad request."})
        try:
            with lock:
                con = connect()
                try:
                    con.execute("BEGIN IMMEDIATE")
                    fn(con, *t)
                    con.execute("COMMIT")
                    STATE["rev"] += 1
                    r = rev()
                except Exception:
                    con.execute("ROLLBACK")
                    raise
                finally:
                    con.close()
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        except sqlite3.IntegrityError as e:
            msg = str(e)
            if "FOREIGN KEY" in msg:
                msg = ("This is still used by bills or payments, so it cannot be deleted."
                       if self.command == "DELETE" else
                       "This entry refers to a product, supplier or customer that does not exist.")
            elif "CHECK" in msg:
                msg = "Some values are not allowed (for example a negative rate or a wrong date)."
            return self.send(409, {"error": msg})
        self.send(200, {"ok": True, "rev": r})

    def do_PUT(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 512 * 1024:
            return self.send(413, {"error": "Too large."})
        try:
            body = json.loads(self.rfile.read(n) or b"null")
            assert isinstance(body, dict)
        except Exception:
            return self.send(400, {"error": "Bad data."})
        self.write(lambda con, col, id_: SAVE[col](con, id_, body))

    def do_DELETE(self):
        self.write(lambda con, col, id_: con.execute("DELETE FROM %s WHERE id=?" % TABLE[col], (id_,)))


def main():
    upgrade()
    daily_backup()
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        print("Godown is already running. Opening http://127.0.0.1:%d" % PORT)
        print("(If you just updated the app, close the other Terminal window first, then start it again.)")
        webbrowser.open("http://127.0.0.1:%d" % PORT)
        return
    url = "http://127.0.0.1:%d" % PORT
    print("=" * 56)
    print(" Godown stock & dues is running")
    print(" Open: " + url)
    print(" Data file: " + DB + "  (schema v%d)" % SCHEMA_VERSION)
    print(" Keep this window open while you work.")
    print(" To stop: close this window or press Ctrl+C.")
    print("=" * 56)
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
