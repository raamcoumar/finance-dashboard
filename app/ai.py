"""AI layer: grounded "ask your money" agent, categoriser, document ingestion.

All numbers come from SQL run by code (read-only connection) — the model only
picks the query, reads the result and explains it in language.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date

import httpx

from . import db, logic

BASE_URL = (os.environ.get("AI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
MODEL = os.environ.get("AI_MODEL") or "gpt-4o-mini"


def _api_key() -> str:
    return os.environ.get("AI_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""


def llm_chat(messages: list[dict], tools: list | None = None, json_mode: bool = False,
             temperature: float = 0.2, max_tokens: int = 1200) -> dict:
    key = _api_key()
    if not key:
        raise RuntimeError("No AI API key configured (set AI_API_KEY)")
    body: dict = {"model": MODEL, "messages": messages, "temperature": temperature, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = httpx.post(
        f"{BASE_URL}/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json=body,
        timeout=120,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"AI provider error {r.status_code}: {r.text[:300]}")
    data = r.json()
    return data["choices"][0]["message"]


# --------------------------------------------------------------------------- #
# "Ask your money" — agent with a read-only SQL tool
# --------------------------------------------------------------------------- #
SQL_SCHEMA = """SQLite tables (database `finance`):
- transactions(id TEXT, date TEXT 'YYYY-MM-DD HH:MM', amount REAL (always >0; direction comes from `type`), type TEXT ('expense' or 'income'), category TEXT, sub TEXT, tags TEXT, note TEXT)
- holdings(id TEXT, name TEXT, type TEXT, invested REAL, current REAL, monthly REAL, note TEXT, sip_day INTEGER, auto INTEGER)
- loans(id TEXT, name TEXT, outstanding REAL, emi REAL, rate REAL, end_date TEXT 'YYYY-MM', note TEXT, emi_day INTEGER)
- subscriptions(id TEXT, name TEXT, amount REAL, cycle TEXT ('monthly'|'quarterly'|'yearly'), next_due TEXT 'YYYY-MM-DD', auto_pay INTEGER, active INTEGER, note TEXT)
- bills(id TEXT, name TEXT, amount REAL, day INTEGER (1-31, day of month), note TEXT, active INTEGER)
- wishlist(id TEXT, name TEXT, price REAL, priority TEXT, note TEXT)
- rules(id TEXT, pattern TEXT, category TEXT, sub TEXT)   -- learned categorisation"""

ASK_SYSTEM = """You are the in-app money assistant for the user's personal finance dashboard (India, currency INR ₹).
Today is {today}.

{SQL_SCHEMA}

How the dashboard defines things (use these definitions in answers):
- "Spend" = transactions with type='expense' EXCLUDING categories in excludedGroups and sub-categories in excludedSubs. type='expense' includes Liabilities→Lent (money lent out counts as spend).
- "Money in" = transactions with type='income' (category Earnings: sub Salary = monthly salary, sub Settlement = refunds, settlements, money lent back). Net = money in − spend for the period.
- Average monthly spend = mean of the monthly spend totals of the last up-to-3 calendar months before the current month that have any spend.
- "Upcoming payments" = bills (recurring on `day`), subscriptions (next_due rolled forward by cycle if past), loan EMIs (on emi_day or 5th, until end_date month), holdings with monthly>0 (SIP/PPF/NPS on sip_day or 5th).
- Net worth = holdings.current + settings.emergencyFund − loans.outstanding.
- Free cash = monthlyIncome − avg monthly spend − sum(holdings.monthly).
- Holdings include mutual funds whose SIPs were stopped by fund houses (monthly=0) — they are still held, don't treat as sold.

Rules:
- NEVER invent numbers. Always call run_sql first to fetch the figures you need. You may run several queries.
- Write plain SQLite SELECT queries (read-only, one statement, no semicolons). Use date(…) / strftime for dates.
- For "what if" questions compute the scenario from real numbers, label the assumptions clearly and show the arithmetic.
- Answer in concise markdown (short bullets, bold key numbers). Format money in Indian style (e.g. ₹1,19,529 · ₹1.2L).
- If data is missing (e.g. no wishlist items, no emergency fund), say so plainly.

Current settings JSON: {settings}"""

ASK_TOOLS = [{
    "type": "function",
    "function": {
        "name": "run_sql",
        "description": "Run a read-only SQLite SELECT query against the finance database and get columns + rows.",
        "parameters": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "A single SQLite SELECT statement (no semicolons)."}},
            "required": ["sql"],
        },
    },
}]


def ask(messages: list[dict]) -> dict:
    state = db.get_state()
    settings = state.get("settings") or {}
    system = ASK_SYSTEM.format(
        today=date.today().isoformat(),
        SQL_SCHEMA=SQL_SCHEMA,
        settings=json.dumps(settings, ensure_ascii=False),
    )
    convo = [{"role": "system", "content": system}]
    for m in (messages or [])[-12:]:
        if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str):
            convo.append({"role": m["role"], "content": m["content"][:4000]})
    if not any(m["role"] == "user" for m in convo):
        raise ValueError("no user message")

    steps = []
    for _ in range(8):
        msg = llm_chat(convo, tools=ASK_TOOLS)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return {"answer": (msg.get("content") or "").strip(), "steps": steps, "model": MODEL}
        convo.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": tool_calls})
        for tc in tool_calls:
            fn = (tc.get("function") or {})
            name = fn.get("name")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            sql = args.get("sql", "")
            if name == "run_sql":
                try:
                    res = db.run_readonly_sql(sql)
                    steps.append({"sql": sql, "row_count": res.get("row_count"), "error": None})
                except Exception as e:  # noqa: BLE001 - report the error back to the model
                    res = {"error": str(e)}
                    steps.append({"sql": sql, "row_count": 0, "error": str(e)})
            else:
                res = {"error": f"unknown tool {name}"}
            convo.append({
                "role": "tool",
                "tool_call_id": tc.get("id"),
                "content": json.dumps(res, ensure_ascii=False, default=str)[:6000],
            })
    return {"answer": "I couldn't finish that — too many query steps. Try asking something more specific.",
            "steps": steps, "model": MODEL}


# --------------------------------------------------------------------------- #
# auto-categorise
# --------------------------------------------------------------------------- #
KNOWN_CATS = ["Food & Drink", "Groceries", "Housing", "Transportation", "Lifestyle",
              "Healthcare", "Personal Care", "Miscellaneous", "Liabilities", "Shopping", "Education"]


def _parse_json_loose(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S | re.I).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, flags=re.S)
        if m:
            return json.loads(m.group(0))
        raise


def categorize(note: str, amount=None) -> dict:
    note = (note or "").strip()
    if not note:
        raise ValueError("note is required")
    hit = db.match_rule(note)
    if hit:
        return hit
    cats, subs = db.distinct_taxonomy()
    tax = db.get_settings().get("taxonomy")
    if isinstance(tax, dict) and tax:
        taxy = "; ".join(f"{c} -> {', '.join(s or [])}" for c, s in tax.items())
        prompt = (
            "You categorise personal-finance expenses for an Indian user. Return JSON only: "
            '{"category": "...", "sub": "...", "confidence": "high|medium|low"}.\n'
            f"The user's configured taxonomy (category -> sub-categories): {taxy}\n"
            "You MUST pick a category from that list and a sub from that category's list "
            "(e.g. Airtel postpaid -> Housing / Utilities; Swiggy, restaurant, cafe -> Food & Drink / "
            "Takeout or Dining Out; Zepto, groceries -> Food & Drink / Groceries; Ola, Uber, fuel -> "
            "Transportation; Netflix, movies -> Lifestyle; pharmacy, doctor -> Healthcare; "
            "personal loan EMI -> Liabilities / Loans). Only if nothing fits, propose a short new sub-category."
        )
    else:
        cat_list = sorted(set(cats) | set(KNOWN_CATS))
        prompt = (
            "You categorise personal-finance expenses for an Indian user. Return JSON only: "
            '{"category": "...", "sub": "...", "confidence": "high|medium|low"}.\n'
            f"Existing categories: {json.dumps(cat_list, ensure_ascii=False)}\n"
            f"Existing sub-categories: {json.dumps(subs, ensure_ascii=False)}\n"
            "Prefer an existing category and sub-category (e.g. Airtel postpaid -> Housing / Utilities; "
            "Swiggy, restaurant, cafe -> Food & Drink with a fitting sub; Zepto, groceries -> Food & Drink / Groceries; "
            "Ola, Uber, fuel -> Transportation; Netflix, movies, books -> Lifestyle; pharmacy, doctor -> Healthcare; "
            "personal loan EMI -> Liabilities / Loans). If nothing fits, propose a short new sub-category."
        )
    user = f"Note: {note}\nAmount: ₹{amount if amount is not None else 'unknown'}"
    msg = llm_chat([
        {"role": "system", "content": prompt},
        {"role": "user", "content": user},
    ], json_mode=True, temperature=0.1, max_tokens=200)
    try:
        out = _parse_json_loose(msg.get("content") or "")
    except Exception:
        out = {"category": "Miscellaneous", "sub": "", "confidence": "low"}
    cat = str(out.get("category") or "Miscellaneous").strip() or "Miscellaneous"
    sub = str(out.get("sub") or "").strip()
    return {"category": cat, "sub": sub, "confidence": str(out.get("confidence") or "medium"), "source": "ai"}


# --------------------------------------------------------------------------- #
# document ingestion (statements, receipts)
# --------------------------------------------------------------------------- #
INGEST_SYSTEM = """You extract structured data from financial documents for an Indian user's personal finance app.
Today is {today}.

Return JSON ONLY, exactly this shape:
{{
  "doc_type": "receipt | bank_statement | investment_statement | other",
  "summary": "one line describing the document",
  "transactions": [
    {{"date": "YYYY-MM-DD", "amount": 1234.5, "category": "...", "sub": "...", "note": "...", "confidence": "high|low"}}
  ],
  "holdings": [
    {{"name": "...", "type": "Mutual Fund SIP|Stocks|PPF|EPF|NPS|FD|Gold|Other", "invested": 0, "current": 0, "monthly": 0, "note": "..."}}
  ]
}}

Rules:
- transactions: real spending only (shops, bills, subscriptions, EMIs...). amount is a POSITIVE rupee number. Skip payments received, transfers between own accounts, opening/closing balances, totals and interest lines. Date format YYYY-MM-DD (the document's year applies if the date omits it). If date is missing use today.
- Use these categories where they fit: {cats}. If none fit, use a short new category.
- Existing sub-categories: {subs}
- holdings: only when the document is an investment statement (mutual fund / NPS / PPF etc.) — give name, type, invested (total contributed), current (value), monthly (SIP amount if a regular contribution is stated, else 0) and a short note. Otherwise return [].
- Output ONLY the JSON object."""

MAX_TEXT = 14000


def ingest_text(text: str, filename: str = "") -> dict:
    text = (text or "").strip()
    if len(text) < 20:
        raise ValueError("could not read any text from that file")
    cats, subs = db.distinct_taxonomy()
    system = INGEST_SYSTEM.format(
        today=date.today().isoformat(),
        cats=", ".join(sorted(set(cats) | set(KNOWN_CATS))),
        subs=", ".join(subs) or "(none)",
    )
    msg = llm_chat([
        {"role": "system", "content": system},
        {"role": "user", "content": f"Filename: {filename or 'document'}\n\n---\n{text[:MAX_TEXT]}"},
    ], json_mode=True, temperature=0.1, max_tokens=2500)
    try:
        out = _parse_json_loose(msg.get("content") or "")
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"AI returned an unreadable extraction: {e}") from e

    txs = []
    for t in out.get("transactions") or []:
        if not isinstance(t, dict):
            continue
        try:
            amt = abs(float(t.get("amount") or 0))
        except (TypeError, ValueError):
            continue
        if amt <= 0:
            continue
        d = str(t.get("date") or "")[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            d = date.today().isoformat()
        txs.append({
            "date": d,
            "amount": round(amt, 2),
            "category": str(t.get("category") or "Miscellaneous").strip()[:60] or "Miscellaneous",
            "sub": str(t.get("sub") or "").strip()[:60],
            "note": str(t.get("note") or "Imported").strip()[:200],
            "confidence": str(t.get("confidence") or "medium"),
        })
    hlds = []
    for h in out.get("holdings") or []:
        if not isinstance(h, dict) or not h.get("name"):
            continue
        hlds.append({
            "name": str(h.get("name")).strip()[:120],
            "type": str(h.get("type") or "Other").strip()[:40],
            "invested": float(h.get("invested") or 0),
            "current": float(h.get("current") or 0),
            "monthly": float(h.get("monthly") or 0),
            "note": str(h.get("note") or "").strip()[:400],
        })
    return {
        "doc_type": str(out.get("doc_type") or "other")[:40],
        "summary": str(out.get("summary") or "").strip()[:300],
        "transactions": txs,
        "holdings": hlds,
        "model": MODEL,
    }
