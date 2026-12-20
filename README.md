# Finance Dashboard

A self-hosted personal finance dashboard — one small Docker container, a single SQLite file, and a fast single-page UI. Built for tracking money in India (₹ formatting, AMFI mutual-fund NAVs, `.NS` stock tickers), but the core budgeting works for any currency you keep.

![Finance Dashboard overview](docs/screenshot.png)

## Features

- **Overview** — net worth, emergency-fund runway, spending by category (donut, this month / last month / year), net cash flow bars, investment allocation with returns, wishlist affordability verdicts, and the next 30 days of upcoming payments.
- **Expenses** — add / edit / delete income and expenses, filter by month, category, sub-category, tag or text; configurable category taxonomy.
- **Investments** — holdings across mutual funds, stocks, PPF, EPF, NPS, FD, gold and more; allocation breakdown; monthly SIPs; one-click NAV/price refresh (AMFI via mfapi.in for mutual funds, Yahoo Finance for stocks).
- **Wishlist** — "can you buy it?" math: buy now · dips into buffer · save up.
- **Recurring** — subscriptions (monthly / quarterly / yearly), bills, and loan EMIs, all rolled into the upcoming-payments calendar and digests.
- **AI tab (optional)** — bring your own OpenAI-compatible API key:
  - *Ask your money*: questions answered from real SQL (the model only writes read-only SELECTs — it never invents numbers).
  - *Categorise* a transaction from its note.
  - *Ingest* a receipt or statement (PDF text, image OCR via Tesseract, CSV/text) into a draft transaction.
  - Daily / weekly digests, optionally posted to a Discord webhook.
- **TV mode** — `http://your-host:8090/?tv=1`: read-only full-screen view with big type, a clock, and ← / → to switch tabs. Great in kiosk mode on a wall display.
- **Backups & safety** — every save goes to SQLite; the server keeps a dated snapshot each day and before any large deletion (30 kept, in `data/snapshots`). Export / import JSON from Settings.

## Quick start

### Docker (published image)

```bash
docker run -d --name finance-dashboard \
  -p 8090:8091 \
  -v finance-data:/data \
  -e TZ=Asia/Kolkata \
  ghcr.io/raamcoumar/finance-dashboard:latest
```

Open <http://localhost:8090>. On a brand-new install it shows bundled sample data so you can look around — your first real edit clears it automatically.

Images are published for `linux/amd64` and `linux/arm64` (Raspberry Pi 4+ / Apple Silicon).

### Docker Compose

```bash
git clone https://github.com/raamcoumar/finance-dashboard.git
cd finance-dashboard
cp .env.example .env      # optional: auth, AI key, Discord webhook
docker compose up -d
```

## Configuration

All configuration is environment variables — everything is optional except the volume.

| Variable | Default | What it does |
| --- | --- | --- |
| `FIN_DB` | `/data/finance.db` | SQLite database path (keep it on the mounted volume). |
| `TZ` | `Asia/Kolkata` | Timezone for dates, digests and the TV clock. |
| `FIN_USERNAME` + `FIN_PASSWORD` | unset | Enable HTTP Basic auth. When unset the app is open — only run it on a trusted network or put it behind a proxy/VPN. `/healthz` stays unauthenticated for health checks. |
| `FIN_AUTH` | unset | Alternative to the two above: `user:password`. |
| `AI_API_KEY` | unset | API key for the AI features. Without it everything else works; AI endpoints return a clear error. |
| `AI_BASE_URL` | `https://api.openai.com/v1` | Any OpenAI-compatible chat-completions endpoint (OpenAI, DeepSeek, Groq, OpenRouter, local Ollama/LM Studio…). |
| `AI_MODEL` | `gpt-4o-mini` | Model name for that endpoint. |
| `DISCORD_WEBHOOK_URL` | unset | Post the daily (08:00) and weekly (Sunday 09:00) digests to a Discord channel. |

Example with auth + DeepSeek:

```bash
docker run -d --name finance-dashboard \
  -p 8090:8091 -v finance-data:/data \
  -e FIN_USERNAME=admin -e FIN_PASSWORD=change-me \
  -e AI_API_KEY=sk-... \
  -e AI_BASE_URL=https://api.deepseek.com/v1 -e AI_MODEL=deepseek-chat \
  ghcr.io/raamcoumar/finance-dashboard:latest
```

## Your data

Everything lives in one folder on the mounted volume (`/data`):

```
/data/finance.db          the database
/data/snapshots/          dated JSON snapshots (daily + before big deletions)
/data/state.bak.json      last state before a save
```

Back the folder up, or use **Settings → Export JSON** for a portable copy.

## TV mode

Open `/?tv=1` full screen on any browser connected to a TV. For a no-chrome display:

```bash
firefox --kiosk "http://your-host:8090/?tv=1"
```

Key controls: `←` / `→` switch between Overview, Investments and Wishlist; `1` `2` `3` jump straight to them. The page re-syncs from the server every 60 seconds.

## Local development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
FIN_DB=./finance.db uvicorn app.main:app --host 0.0.0.0 --port 8091
pytest -q
```

No build step: the frontend is one `web/index.html` with inline CSS/JS.

## Notes and limitations

- **Single user.** There are no accounts; use basic auth or a VPN if you expose it beyond your LAN.
- **India-focused defaults.** Currency formatting is INR and the investment tab talks to AMFI (Indian mutual funds) and Yahoo Finance. The budgeting itself is currency-agnostic.
- **AI is optional and read-only.** The assistant can only run `SELECT` queries against a read-only SQLite connection.
- The whole state is sent as JSON on each save. That is plenty fast for a personal dataset (thousands of transactions) and keeps the app simple.

## License

MIT — see [LICENSE](LICENSE).
