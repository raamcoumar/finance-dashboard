"""Discord notifications via a channel webhook (optional).

Set DISCORD_WEBHOOK_URL to a Discord webhook URL to receive the daily and
weekly money digests. Without it, digests are still stored and shown in-app.
"""
from __future__ import annotations

import os

import httpx


def send_discord(text: str) -> bool:
    url = os.environ.get("DISCORD_WEBHOOK_URL") or ""
    if not url:
        return False
    try:
        r = httpx.post(url, json={"content": text[:1950]}, timeout=15)
        return r.status_code < 300
    except httpx.HTTPError:
        return False
