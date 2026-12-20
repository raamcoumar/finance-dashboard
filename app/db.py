"""SQLite storage for the finance app.

The API speaks the same JSON shape the original single-file dashboard used:
  {version, demo, settings, tx[], investments[], loans[], subscriptions[], bills[], wishlist[]}
so the existing frontend keeps working, while everything is stored in real
tables and can be queried with SQL (used by the AI assistant).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

DB_PATH = os.environ.get("FIN_DB", "/data/finance.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS transactions(
  id TEXT PRIMARY KEY,
  date TEXT NOT NULL,
  amount REAL NOT NULL,
  type TEXT DEFAULT 'expense',
  category TEXT DEFAULT '',
  sub TEXT DEFAULT '',
  tags TEXT DEFAULT '',
  note TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_tx_date ON transactions(date);
CREATE INDEX IF NOT EXISTS ix_tx_cat ON transactions(category, sub);
CREATE TABLE IF NOT EXISTS holdings(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT DEFAULT '',
  invested REAL DEFAULT 0,
  current REAL DEFAULT 0,
  monthly REAL DEFAULT 0,
  note TEXT DEFAULT '',
  sip_day INTEGER,
  auto INTEGER DEFAULT 0,
  ord INTEGER DEFAULT 0,
  symbol TEXT DEFAULT '',
  units REAL DEFAULT 0,
  price_src TEXT DEFAULT '',
  price_date TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS loans(
  id TEXT PRIMARY KEY,
  name TEXT,
  outstanding REAL DEFAULT 0,
  emi REAL DEFAULT 0,
  rate REAL,
  end_date TEXT,
  note TEXT DEFAULT '',
  emi_day INTEGER
);
CREATE TABLE IF NOT EXISTS subscriptions(
  id TEXT PRIMARY KEY,
  name TEXT,
  amount REAL DEFAULT 0,
  cycle TEXT DEFAULT 'monthly',
  next_due TEXT,
  auto_pay INTEGER DEFAULT 1,
  active INTEGER DEFAULT 1,
  note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS bills(
  id TEXT PRIMARY KEY,
  name TEXT,
  amount REAL DEFAULT 0,
  day INTEGER DEFAULT 1,
  note TEXT DEFAULT '',
  active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS wishlist(
  id TEXT PRIMARY KEY,
  name TEXT,
  price REAL DEFAULT 0,
  priority TEXT DEFAULT 'Medium',
  note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS rules(
  id TEXT PRIMARY KEY,
  pattern TEXT UNIQUE,
  category TEXT,
  sub TEXT DEFAULT '',
  source TEXT DEFAULT 'learned',
  hits INTEGER DEFAULT 0,
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS digests(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT,
  created_at TEXT,
  text TEXT,
  sent INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chats(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session TEXT DEFAULT 'default',
  role TEXT,
  content TEXT,
  created_at TEXT
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    d = os.path.dirname(DB_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    con = connect()
    try:
        con.executescript(SCHEMA)
        # lightweight migrations: add new optional columns to existing tables
        cols = {r[1] for r in con.execute("PRAGMA table_info(holdings)")}
        for name, ddl in (("symbol", "TEXT DEFAULT ''"), ("units", "REAL DEFAULT 0"),
                          ("price_src", "TEXT DEFAULT ''"), ("price_date", "TEXT DEFAULT ''")):
            if name not in cols:
                con.execute(f"ALTER TABLE holdings ADD COLUMN {name} {ddl}")
        con.commit()
    finally:
        con.close()


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _i(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _b(v, default=True):
    if v is None:
        return 1 if default else 0
    return 1 if bool(v) else 0


# --------------------------------------------------------------------------- #
# state <-> tables
# --------------------------------------------------------------------------- #
def get_state() -> dict:
    con = connect()
    try:
        settings_row = con.execute("SELECT value FROM settings WHERE key='settings'").fetchone()
        settings = json.loads(settings_row["value"]) if settings_row else {}
        tx = [dict(r) for r in con.execute("SELECT * FROM transactions ORDER BY date DESC, id")]
        holdings = []
        for r in con.execute("SELECT * FROM holdings ORDER BY ord, id"):
            h = dict(r)
            if h.pop("sip_day") is not None:
                h["sipDay"] = r["sip_day"]
            if h.pop("auto"):
                h["auto"] = True
            price_src = h.pop("price_src")
            price_date = h.pop("price_date")
            if price_src:
                h["priceSrc"] = price_src
            if price_date:
                h["priceDate"] = price_date
            if not h.get("symbol"):
                h.pop("symbol", None)
            holdings.append(h)
        loans = []
        for r in con.execute("SELECT * FROM loans ORDER BY id"):
            l = dict(r)
            if l.pop("emi_day") is not None:
                l["emiDay"] = r["emi_day"]
            l["endDate"] = l.pop("end_date")
            loans.append(l)
        subs = []
        for r in con.execute("SELECT * FROM subscriptions ORDER BY name"):
            s = dict(r)
            s["nextDue"] = s.pop("next_due")
            s["autoPay"] = bool(s.pop("auto_pay"))
            s["active"] = bool(s["active"])
            subs.append(s)
        bills = [
            dict(r, active=bool(r["active"]))
            for r in con.execute("SELECT * FROM bills ORDER BY day, name")
        ]
        wish = [dict(r) for r in con.execute("SELECT * FROM wishlist ORDER BY price DESC")]
        meta = {r["key"]: r["value"] for r in con.execute("SELECT * FROM meta")}
        return {
            "version": 1,
            "demo": meta.get("demo") == "1",
            "settings": settings,
            "tx": tx,
            "investments": holdings,
            "loans": loans,
            "subscriptions": subs,
            "bills": bills,
            "wishlist": wish,
            "db": {
                "updatedAt": meta.get("updated_at"),
            },
        }
    finally:
        con.close()


def validate_state(p: dict) -> None:
    if not isinstance(p, dict):
        raise ValueError("state must be an object")
    if not isinstance(p.get("tx"), list):
        raise ValueError("state.tx must be a list")
    for k in ("investments", "loans", "subscriptions", "bills", "wishlist"):
        if p.get(k) is not None and not isinstance(p.get(k), list):
            raise ValueError(f"state.{k} must be a list")
    if p.get("settings") is not None and not isinstance(p.get("settings"), dict):
        raise ValueError("state.settings must be an object")
    for t in p["tx"][:5000]:
        if not isinstance(t, dict) or "date" not in t or "amount" not in t:
            raise ValueError("every transaction needs date and amount")


SNAPSHOT_KEEP = 30


def _is_big_drop(old: dict, new: dict) -> bool:
    """True when a PUT would wipe or halve the user's transactions / holdings."""
    for k in ("tx", "investments"):
        o, n = len(old.get(k) or []), len(new.get(k) or [])
        if o > 0 and n == 0:
            return True
        if o >= 10 and n < o * 0.5:
            return True
    return False


def snapshot_state(backup_dir: str, old: dict, new: dict | None = None) -> str | None:
    """Keep timestamped copies of the previous state in <backup_dir>/snapshots.

    Written on the first save of each day and before any save that drops a lot of
    data (clear all, bad import, stale client). Oldest beyond SNAPSHOT_KEEP pruned.
    """
    snap_dir = os.path.join(backup_dir, "snapshots")
    try:
        os.makedirs(snap_dir, exist_ok=True)
        existing = sorted(f for f in os.listdir(snap_dir) if f.startswith("state-") and f.endswith(".json"))
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        today = stamp[:8]
        big_drop = new is not None and _is_big_drop(old, new)
        if not big_drop and any(f.startswith(f"state-{today}") for f in existing):
            return None
        if not (old.get("tx") or old.get("investments")):
            return None  # nothing worth keeping
        name = f"state-{stamp}{'-predrop' if big_drop else ''}.json"
        with open(os.path.join(snap_dir, name), "w") as fh:
            json.dump(old, fh, ensure_ascii=False)
        existing.append(name)
        for f in sorted(existing)[:-SNAPSHOT_KEEP]:
            os.remove(os.path.join(snap_dir, f))
        return name
    except OSError:
        return None


def put_state(p: dict, backup_dir: str | None = None) -> dict:
    """Replace the whole finance dataset in one transaction (rules/digests kept)."""
    validate_state(p)
    if backup_dir:
        try:
            os.makedirs(backup_dir, exist_ok=True)
            old = get_state()
            with open(os.path.join(backup_dir, "state.bak.json"), "w") as fh:
                json.dump(old, fh, ensure_ascii=False)
            snapshot_state(backup_dir, old, p)
        except OSError:
            pass
    con = connect()
    try:
        with con:  # single transaction
            for tbl in ("transactions", "holdings", "loans", "subscriptions", "bills", "wishlist"):
                con.execute(f"DELETE FROM {tbl}")
            con.execute(
                "INSERT INTO settings(key, value) VALUES('settings', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (json.dumps(p.get("settings") or {}, ensure_ascii=False),),
            )
            for t in p["tx"]:
                con.execute(
                    "INSERT OR REPLACE INTO transactions(id, date, amount, type, category, sub, tags, note) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        str(t.get("id") or os.urandom(5).hex()),
                        str(t.get("date") or ""),
                        _f(t.get("amount")),
                        t.get("type") or "expense",
                        t.get("category") or "",
                        t.get("sub") or "",
                        t.get("tags") or "",
                        t.get("note") or "",
                    ),
                )
            for n, h in enumerate(p.get("investments") or []):
                con.execute(
                    "INSERT OR REPLACE INTO holdings(id, name, type, invested, current, monthly, note, sip_day, auto, ord, symbol, units, price_src, price_date) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(h.get("id") or os.urandom(5).hex()),
                        h.get("name") or "Holding",
                        h.get("type") or "Other",
                        _f(h.get("invested")),
                        _f(h.get("current")),
                        _f(h.get("monthly")),
                        h.get("note") or "",
                        h.get("sipDay") if h.get("sipDay") not in (None, "") else None,
                        _b(h.get("auto"), False),
                        n,
                        str(h.get("symbol") or ""),
                        _f(h.get("units")),
                        str(h.get("priceSrc") or ""),
                        str(h.get("priceDate") or ""),
                    ),
                )
            for l in p.get("loans") or []:
                con.execute(
                    "INSERT OR REPLACE INTO loans(id, name, outstanding, emi, rate, end_date, note, emi_day) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        str(l.get("id") or os.urandom(5).hex()),
                        l.get("name") or "Loan",
                        _f(l.get("outstanding")),
                        _f(l.get("emi")),
                        _f(l.get("rate")),
                        l.get("endDate") or "",
                        l.get("note") or "",
                        l.get("emiDay") if l.get("emiDay") not in (None, "") else None,
                    ),
                )
            for s in p.get("subscriptions") or []:
                con.execute(
                    "INSERT OR REPLACE INTO subscriptions(id, name, amount, cycle, next_due, auto_pay, active, note) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (
                        str(s.get("id") or os.urandom(5).hex()),
                        s.get("name") or "Subscription",
                        _f(s.get("amount")),
                        s.get("cycle") or "monthly",
                        s.get("nextDue") or "",
                        _b(s.get("autoPay")),
                        _b(s.get("active")),
                        s.get("note") or "",
                    ),
                )
            for b in p.get("bills") or []:
                con.execute(
                    "INSERT OR REPLACE INTO bills(id, name, amount, day, note, active) VALUES(?,?,?,?,?,?)",
                    (
                        str(b.get("id") or os.urandom(5).hex()),
                        b.get("name") or "Bill",
                        _f(b.get("amount")),
                        _i(b.get("day"), 1),
                        b.get("note") or "",
                        _b(b.get("active")),
                    ),
                )
            for w in p.get("wishlist") or []:
                con.execute(
                    "INSERT OR REPLACE INTO wishlist(id, name, price, priority, note) VALUES(?,?,?,?,?)",
                    (
                        str(w.get("id") or os.urandom(5).hex()),
                        w.get("name") or "Item",
                        _f(w.get("price")),
                        w.get("priority") or "Medium",
                        w.get("note") or "",
                    ),
                )
            con.execute(
                "INSERT INTO meta(key, value) VALUES('updated_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (now_iso(),),
            )
            # remember whether the saved state is still the built-in sample data
            if p.get("demo"):
                con.execute("INSERT INTO meta(key, value) VALUES('demo', '1') "
                            "ON CONFLICT(key) DO UPDATE SET value='1'")
            else:
                con.execute("DELETE FROM meta WHERE key='demo'")
    finally:
        con.close()
    return get_state()


# --------------------------------------------------------------------------- #
# read-only SQL for the AI assistant
# --------------------------------------------------------------------------- #
_FORBIDDEN = ("insert", "update", "delete", "drop", "alter", "attach", "detach",
              "pragma", "create", "replace", "vacuum", "reindex", "analyze", "begin")


def run_readonly_sql(sql: str, max_rows: int = 200) -> dict:
    if not isinstance(sql, str) or not sql.strip():
        raise ValueError("empty SQL")
    s = sql.strip()
    while s.endswith(";"):
        s = s[:-1].strip()
    if ";" in s:
        raise ValueError("only one statement is allowed (no semicolons)")
    low = re.sub(r"\s+", " ", s.lower())
    if not (low.startswith("select") or low.startswith("with")):
        raise ValueError("only SELECT queries are allowed")
    if re.search(r"\b(" + "|".join(_FORBIDDEN) + r")\b", low):
        raise ValueError("only read-only SELECT queries are allowed")
    con = connect()
    try:
        con.execute("PRAGMA query_only = ON")
        cur = con.execute(s)
        rows = cur.fetchmany(max_rows + 1)
        cols = [d[0] for d in cur.description or []]
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        return {
            "columns": cols,
            "rows": [[(r[c] if isinstance(r, sqlite3.Row) else r[i]) for i, c in enumerate(cols)] for r in rows],
            "row_count": len(rows),
            "truncated": truncated,
        }
    finally:
        con.close()


# --------------------------------------------------------------------------- #
# rules / digests / chats
# --------------------------------------------------------------------------- #
def match_rule(note: str):
    if not note:
        return None
    con = connect()
    try:
        rows = con.execute("SELECT * FROM rules ORDER BY length(pattern) DESC").fetchall()
        low = note.lower()
        for r in rows:
            if r["pattern"] and r["pattern"].lower() in low:
                with con:
                    con.execute("UPDATE rules SET hits = hits + 1 WHERE id=?", (r["id"],))
                return {"category": r["category"], "sub": r["sub"] or "", "source": "rule", "pattern": r["pattern"]}
        return None
    finally:
        con.close()


def upsert_rule(pattern: str, category: str, sub: str = "", source: str = "learned") -> None:
    pattern = (pattern or "").strip().lower()
    if not pattern or not category:
        return
    con = connect()
    try:
        with con:
            row = con.execute("SELECT id FROM rules WHERE pattern=?", (pattern,)).fetchone()
            if row:
                con.execute("UPDATE rules SET category=?, sub=? WHERE id=?", (category, sub or "", row["id"]))
            else:
                con.execute(
                    "INSERT INTO rules(id, pattern, category, sub, source, created_at) VALUES(?,?,?,?,?,?)",
                    (os.urandom(5).hex(), pattern, category, sub or "", source, now_iso()),
                )
    finally:
        con.close()


def add_digest(kind: str, text: str, sent: bool = False) -> int:
    con = connect()
    try:
        with con:
            cur = con.execute(
                "INSERT INTO digests(kind, created_at, text, sent) VALUES(?,?,?,?)",
                (kind, now_iso(), text, 1 if sent else 0),
            )
            return cur.lastrowid
    finally:
        con.close()


def list_digests(limit: int = 10):
    con = connect()
    try:
        return [dict(r) for r in con.execute("SELECT * FROM digests ORDER BY id DESC LIMIT ?", (limit,))]
    finally:
        con.close()


def last_digest(kind: str):
    con = connect()
    try:
        r = con.execute("SELECT * FROM digests WHERE kind=? ORDER BY id DESC LIMIT 1", (kind,)).fetchone()
        return dict(r) if r else None
    finally:
        con.close()


def distinct_taxonomy():
    con = connect()
    try:
        cats = [r[0] for r in con.execute("SELECT DISTINCT category FROM transactions WHERE category != '' ORDER BY 1")]
        subs = [r[0] for r in con.execute("SELECT DISTINCT sub FROM transactions WHERE sub != '' ORDER BY 1")]
        return cats, subs
    finally:
        con.close()


def get_settings() -> dict:
    con = connect()
    try:
        row = con.execute("SELECT value FROM settings WHERE key='settings'").fetchone()
        return json.loads(row[0]) if row else {}
    finally:
        con.close()


def db_stats() -> dict:
    con = connect()
    try:
        return {
            "tx": con.execute("SELECT COUNT(*) c FROM transactions").fetchone()["c"],
            "holdings": con.execute("SELECT COUNT(*) c FROM holdings").fetchone()["c"],
            "rules": con.execute("SELECT COUNT(*) c FROM rules").fetchone()["c"],
            "digests": con.execute("SELECT COUNT(*) c FROM digests").fetchone()["c"],
        }
    finally:
        con.close()
