"""Live price lookups for holdings.

- Mutual funds: mfapi.in (AMFI NAV data), keyed by the AMFI scheme code.
- Stocks: Yahoo Finance chart endpoint, keyed by the exchange ticker (e.g. SOUTHBANK.NS).

These only READ public quote data; the caller decides what to do with the result.
"""
from __future__ import annotations

import datetime as dt

import httpx

_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) finance-dashboard/1.0"}
_TIMEOUT = 15.0
_IST = dt.timezone(dt.timedelta(hours=5, minutes=30))


def mf_nav(scheme_code: str) -> tuple[float, str]:
    """Latest NAV for an AMFI scheme code → (nav, 'YYYY-MM-DD')."""
    r = httpx.get(f"https://api.mfapi.in/mf/{scheme_code}/latest", headers=_UA, timeout=_TIMEOUT)
    r.raise_for_status()
    row = r.json()["data"][0]
    day, month, year = row["date"].split("-")  # DD-MM-YYYY
    return float(row["nav"]), f"{year}-{month}-{day}"


def stock_price(symbol: str) -> tuple[float, str]:
    """Latest traded price for a Yahoo ticker → (price, 'YYYY-MM-DD')."""
    r = httpx.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
        params={"range": "1d", "interval": "1d"},
        headers=_UA,
        timeout=_TIMEOUT,
    )
    r.raise_for_status()
    meta = r.json()["chart"]["result"][0]["meta"]
    price = meta.get("regularMarketPrice")
    if price is None:
        raise ValueError("no price in response")
    ts = meta.get("regularMarketTime")
    day = dt.datetime.fromtimestamp(ts, _IST).date() if ts else dt.date.today()
    return float(price), day.isoformat()


def quote(src: str, symbol: str) -> tuple[float, str]:
    """Dispatch by price source ('mf' or 'stock')."""
    if src == "mf":
        return mf_nav(symbol)
    if src == "stock":
        return stock_price(symbol)
    raise ValueError(f"unknown price source: {src!r}")


def refresh(holdings: list[dict]) -> list[dict]:
    """Fetch quotes for holdings that have symbol + units + priceSrc.

    Returns one entry per priceable holding:
      {id, ok, price, date, current}  or  {id, ok: False, error}
    """
    out: list[dict] = []
    for h in holdings:
        src = (h.get("priceSrc") or "").strip()
        sym = (h.get("symbol") or "").strip()
        units = float(h.get("units") or 0)
        if not (src and sym and units > 0):
            continue
        item = {"id": h.get("id"), "name": h.get("name")}
        try:
            price, day = quote(src, sym)
            item.update(ok=True, price=round(price, 4), date=day, current=round(units * price, 2))
        except Exception as e:  # noqa: BLE001
            item.update(ok=False, error=str(e)[:200])
        out.append(item)
    return out
