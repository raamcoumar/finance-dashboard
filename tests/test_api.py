"""Smoke tests for the finance app API (run with: pytest -q)."""
import datetime

import pytest
from fastapi.testclient import TestClient

from app import db, logic
from app import main as main_mod


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(main_mod, "DATA_DIR", str(tmp_path))
    db.init_db()
    with TestClient(main_mod.app) as c:
        yield c


STATE = {
    "settings": {"monthlyIncome": 100000, "excludedGroups": [], "excludedSubs": ["Lent"]},
    "tx": [
        {"id": "a1", "date": "2026-11-04 10:00", "amount": 500, "type": "expense",
         "category": "Food & Drink", "sub": "Takeout", "note": "Swiggy"},
        {"id": "a2", "date": "2026-11-05 10:00", "amount": 9000, "type": "expense",
         "category": "Liabilities", "sub": "Lent", "note": "Lent to friend"},
        {"id": "a3", "date": "2026-11-01 08:00", "amount": 100000, "type": "income",
         "category": "Earnings", "sub": "Salary", "note": "Salary"},
    ],
    "investments": [
        {"id": "h1", "name": "SBI ELSS", "type": "Mutual Fund SIP", "invested": 1000,
         "current": 1200, "monthly": 500, "note": "", "units": 10.5, "symbol": "119723",
         "priceSrc": "mf", "priceDate": "2026-12-16"},
    ],
    "loans": [{"id": "l1", "name": "Loan", "outstanding": 5000, "emi": 1000, "endDate": "2028-01", "emiDay": 5}],
    "subscriptions": [{"id": "s1", "name": "Sub", "amount": 300, "cycle": "monthly",
                       "nextDue": "2020-01-02", "autoPay": True, "active": True}],
    "bills": [{"id": "b1", "name": "Rent", "amount": 16000, "day": 1, "active": True}],
    "wishlist": [{"id": "w1", "name": "Laptop", "price": 120000, "priority": "High"}],
}


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_state_roundtrip_and_validation(client):
    r = client.put("/api/state", json=STATE)
    assert r.status_code == 200 and r.json()["tx"] == 3
    got = client.get("/api/state").json()
    by_id = {t["id"]: t for t in got["tx"]}
    assert by_id["a1"]["category"] == "Food & Drink"
    assert by_id["a3"]["type"] == "income" and by_id["a3"]["sub"] == "Salary"
    assert got["subscriptions"][0]["nextDue"] == "2020-01-02"
    assert got["bills"][0]["day"] == 1
    inv = got["investments"][0]
    assert inv["units"] == 10.5 and inv["symbol"] == "119723" and inv["priceSrc"] == "mf" and inv["priceDate"] == "2026-12-16"
    bad = client.put("/api/state", json={"investments": []})
    assert bad.status_code == 400


def test_snapshots_daily_and_before_wipe(client, tmp_path):
    snap = tmp_path / "snapshots"
    client.put("/api/state", json=STATE)            # empty DB → nothing to snapshot
    assert not snap.exists() or not list(snap.iterdir())
    client.put("/api/state", json=STATE)            # first save of the day with data
    assert len(list(snap.iterdir())) == 1
    client.put("/api/state", json=STATE)            # same day, no drop → no new file
    assert len(list(snap.iterdir())) == 1
    wiped = dict(STATE, tx=[], investments=[])
    client.put("/api/state", json=wiped)            # wipe → pre-drop snapshot
    files = sorted(p.name for p in snap.iterdir())
    assert len(files) == 2 and any(f.endswith("-predrop.json") for f in files)
    import json as _json
    pre = _json.loads((snap / [f for f in files if f.endswith("-predrop.json")][0]).read_text())
    assert len(pre["tx"]) == 3                      # the snapshot holds the data before the wipe


def test_readonly_sql_guards(client):
    client.put("/api/state", json=STATE)
    ok = db.run_readonly_sql("SELECT COUNT(*) AS n FROM transactions")
    assert ok["rows"][0][0] == 3
    for q in ("DELETE FROM transactions", "SELECT 1; DROP TABLE transactions",
              "PRAGMA table_info(transactions)", "UPDATE transactions SET amount=0"):
        with pytest.raises(ValueError):
            db.run_readonly_sql(q)


def test_upcoming_and_metrics(client):
    client.put("/api/state", json=STATE)
    st = client.get("/api/state").json()
    up = logic.upcoming(st, 30, base=datetime.date(2026, 12, 17))
    kinds = {i["kind"] for i in up}
    assert {"bill", "loan", "sip", "subscription"} <= kinds  # subscription rolls forward from 2020
    m = logic.metrics(st, base=datetime.date(2026, 12, 17))
    assert m["avgExp"] == 500  # the Lent row is excluded; the income row is not spend
    assert m["freeCash"] == 100000 - 500 - 500
    assert m["netWorth"] == 1200 - 5000
    inc = db.run_readonly_sql("SELECT SUM(amount) FROM transactions WHERE type='income'")
    assert inc["rows"][0][0] == 100000


def test_price_refresh_skips_unconfigured_holdings():
    from app import prices
    assert prices.refresh([{"id": "h1", "name": "PPF"}]) == []          # no symbol/units → skipped
    out = prices.refresh([{"id": "h2", "priceSrc": "bogus", "symbol": "X", "units": 2}])
    assert len(out) == 1 and out[0]["ok"] is False                     # unknown source → reported, not raised


def test_demo_flag_persists(client):
    r = client.put("/api/state", json=dict(STATE, demo=True))
    assert r.status_code == 200
    assert client.get("/api/state").json()["demo"] is True
    r = client.put("/api/state", json=STATE)
    assert r.status_code == 200
    assert client.get("/api/state").json()["demo"] is False


def test_basic_auth_when_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "auth.db"))
    monkeypatch.setattr(main_mod, "DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FIN_USERNAME", "admin")
    monkeypatch.setenv("FIN_PASSWORD", "s3cret")
    db.init_db()
    with TestClient(main_mod.app) as c:
        assert c.get("/api/state").status_code == 401
        assert c.get("/healthz").status_code == 200          # health check stays open
        assert c.get("/api/state", auth=("admin", "wrong")).status_code == 401
        r = c.get("/api/state", auth=("admin", "s3cret"))
        assert r.status_code == 200 and "tx" in r.json()


def test_basic_auth_via_fin_auth_string(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "auth2.db"))
    monkeypatch.setattr(main_mod, "DATA_DIR", str(tmp_path))
    monkeypatch.delenv("FIN_USERNAME", raising=False)
    monkeypatch.delenv("FIN_PASSWORD", raising=False)
    monkeypatch.setenv("FIN_AUTH", "me:pass:word")          # password may contain ':'
    db.init_db()
    with TestClient(main_mod.app) as c:
        assert c.get("/api/metrics").status_code == 401
        assert c.get("/api/metrics", auth=("me", "pass:word")).status_code == 200
