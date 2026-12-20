"""Deterministic finance math shared by the API: upcoming payments, metrics, digest text."""
from __future__ import annotations

import calendar
from datetime import date, timedelta


def _clamp_day(y: int, m: int, day: int) -> date:
    last = calendar.monthrange(y, m)[1]
    return date(y, m, max(1, min(int(day or 1), last)))


def next_on_day(day, base: date | None = None) -> date:
    base = base or date.today()
    d = _clamp_day(base.year, base.month, day)
    if d < base:
        y, m = (base.year + 1, 1) if base.month == 12 else (base.year, base.month + 1)
        d = _clamp_day(y, m, day)
    return d


def _add_months(d: date, n: int) -> date:
    y = d.year + (d.month - 1 + n) // 12
    m = (d.month - 1 + n) % 12 + 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(d.day, last))


def _parse_date(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (ValueError, TypeError):
        return None


def next_due_date(sub: dict, base: date | None = None):
    base = base or date.today()
    d = _parse_date(sub.get("nextDue"))
    if not d:
        return None
    step = {"yearly": 12, "quarterly": 3}.get(sub.get("cycle") or "monthly", 1)
    for _ in range(600):
        if d >= base:
            break
        d = _add_months(d, step)
    return d


def upcoming(state: dict, days: int = 30, base: date | None = None):
    base = base or date.today()
    end = base + timedelta(days=days)
    items = []

    def push(d, kind, name, amount, note=""):
        if not d or d < base or d > end:
            return
        items.append({"date": d.isoformat(), "kind": kind, "name": name,
                      "amount": float(amount or 0), "note": note or ""})

    for b in state.get("bills") or []:
        if b.get("active") is False:
            continue
        push(next_on_day(b.get("day"), base), "bill", b.get("name") or "Bill", b.get("amount"), b.get("note"))
    for s in state.get("subscriptions") or []:
        if s.get("active") is False:
            continue
        push(next_due_date(s, base), "subscription", s.get("name") or "Subscription", s.get("amount"), s.get("note"))
    for l in state.get("loans") or []:
        emi = float(l.get("emi") or 0)
        if emi <= 0:
            continue
        d = next_on_day(l.get("emiDay") or 5, base)
        if l.get("endDate") and d.isoformat()[:7] > str(l.get("endDate")):
            continue
        push(d, "loan", (l.get("name") or "Loan") + " EMI", emi)
    for h in state.get("investments") or []:
        mo = float(h.get("monthly") or 0)
        if mo <= 0:
            continue
        kind = {"PPF": "ppf", "NPS": "nps"}.get(h.get("type") or "", "sip")
        push(next_on_day(h.get("sipDay") or 5, base), kind, h.get("name") or "SIP", mo)
    items.sort(key=lambda x: (x["date"], -x["amount"]))
    return items


def metrics(state: dict, base: date | None = None) -> dict:
    base = base or date.today()
    s = state.get("settings") or {}
    income = float(s.get("monthlyIncome") or 0)
    excluded = set(s.get("excludedGroups") or [])
    excluded_subs = set(s.get("excludedSubs") or [])

    def is_spend(t):
        return (t.get("type") == "expense"
                and (t.get("category") or "Miscellaneous") not in excluded
                and (t.get("sub") or "") not in excluded_subs)

    by_month: dict[str, float] = {}
    for t in state.get("tx") or []:
        if not is_spend(t):
            continue
        k = str(t.get("date") or "")[:7]
        by_month[k] = by_month.get(k, 0) + float(t.get("amount") or 0)
    cur_key = base.isoformat()[:7]
    prev = sorted([k for k, v in by_month.items() if k < cur_key and v > 0])[-3:]
    avg = sum(by_month[k] for k in prev) / len(prev) if prev else by_month.get(cur_key, 0)
    cur = by_month.get(cur_key, 0)
    holdings = state.get("investments") or []
    sip_total = sum(float(h.get("monthly") or 0) for h in holdings)
    invested = sum(float(h.get("invested") or 0) for h in holdings)
    current = sum(float(h.get("current") or 0) for h in holdings)
    loans = state.get("loans") or []
    loan_out = sum(float(l.get("outstanding") or 0) for l in loans)
    loan_emi = sum(float(l.get("emi") or 0) for l in loans)
    subs = [x for x in (state.get("subscriptions") or []) if x.get("active") is not False]

    def sub_monthly(x):
        return float(x.get("amount") or 0) / {"yearly": 12, "quarterly": 3}.get(x.get("cycle") or "monthly", 1)

    sub_monthly_total = sum(sub_monthly(x) for x in subs)
    ef = float(s.get("emergencyFund") or 0)
    return {
        "income": income,
        "avgExp": round(avg, 2),
        "curExp": round(cur, 2),
        "sipTotal": sip_total,
        "freeCash": round(income - avg - sip_total, 2),
        "ef": ef,
        "runway": round(ef / avg, 2) if avg > 0 else None,
        "invested": round(invested, 2),
        "current": round(current, 2),
        "gain": round(current - invested, 2),
        "loanOutstanding": round(loan_out, 2),
        "loanEmi": round(loan_emi, 2),
        "netWorth": round(current + ef - loan_out, 2),
        "subMonthly": round(sub_monthly_total, 2),
        "subActive": len(subs),
        "curMonthKey": cur_key,
    }


def fmt_inr(v) -> str:
    v = float(v or 0)
    neg = v < 0
    whole = int(round(abs(v)))
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("−₹" if neg else "₹") + s


def _short_date(d: date) -> str:
    return d.strftime("%a %-d %b") if hasattr(d, "strftime") else str(d)


def digest_text(state: dict, kind: str = "daily", base: date | None = None) -> str:
    base = base or date.today()
    m = metrics(state, base)
    up = upcoming(state, 7, base)
    lines = []
    if kind == "weekly":
        lines.append(f"**Weekly money digest · {_short_date(base)}**")
    else:
        lines.append(f"**Money check · {_short_date(base)}**")
    if up:
        lines.append("")
        lines.append("**Due in the next 7 days**")
        for u in up:
            lines.append(f"• {_short_date(date.fromisoformat(u['date']))} — {u['name']} {fmt_inr(u['amount'])}")
        lines.append(f"Total: {fmt_inr(sum(u['amount'] for u in up))}")
    else:
        lines.append("")
        lines.append("Nothing due in the next 7 days.")
    month_name = base.strftime("%b")
    delta = m["curExp"] - m["avgExp"]
    lines.append("")
    lines.append(
        f"**{month_name} so far:** {fmt_inr(m['curExp'])} vs avg {fmt_inr(m['avgExp'])}/mo "
        f"({'+' if delta >= 0 else '−'}{fmt_inr(abs(delta))})"
    )
    lines.append(
        f"**Free cash:** {fmt_inr(m['freeCash'])}/mo · EF runway {m['runway'] if m['runway'] is not None else '—'} mo"
    )
    if kind == "weekly":
        lines.append("")
        lines.append(
            f"**Investments:** {fmt_inr(m['current'])} (invested {fmt_inr(m['invested'])}, "
            f"{'+' if m['gain'] >= 0 else '−'}{fmt_inr(abs(m['gain']))}) · SIPs {fmt_inr(m['sipTotal'])}/mo"
        )
        lines.append(
            f"**Subscriptions:** {fmt_inr(m['subMonthly'])}/mo across {m['subActive']} active · "
            f"net worth {fmt_inr(m['netWorth'])}"
        )
    return "\n".join(lines)
