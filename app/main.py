"""Finance app backend: FastAPI + SQLite + AI endpoints + daily digest job.

Run:  uvicorn app.main:app --host 0.0.0.0 --port 8091
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import io
import os
import shutil
import subprocess
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import ai, db, logic, notify, prices

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.environ.get("FIN_WEB_DIR") or os.path.join(HERE, "web")
DATA_DIR = os.path.dirname(db.DB_PATH) or "/data"


# --------------------------------------------------------------------------- #
# document text extraction
# --------------------------------------------------------------------------- #
def extract_text(filename: str, data: bytes) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as e:  # pragma: no cover
            raise ValueError("PDF support missing (pypdf)") from e
        reader = PdfReader(io.BytesIO(data))
        parts = []
        for page in reader.pages[:20]:
            try:
                parts.append(page.extract_text() or "")
            except Exception:  # noqa: BLE001
                continue
        text = "\n".join(parts)
        if len(text.strip()) < 20:
            raise ValueError("This PDF has no text layer (scanned image?). Export a text PDF or upload a photo.")
        return text
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"):
        if not shutil.which("tesseract"):
            raise ValueError("OCR is not available in this deployment")
        tmp = tempfile.NamedTemporaryFile(suffix=ext, delete=False)
        try:
            tmp.write(data)
            tmp.close()
            out = subprocess.run(["tesseract", tmp.name, "stdout", "--psm", "6"],
                                 capture_output=True, text=True, timeout=60)
            text = out.stdout or ""
            if len(text.strip()) < 10:
                raise ValueError("Could not read any text from that image")
            return text
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
    # csv / txt / json / html and anything else decodable
    return data.decode("utf-8", errors="ignore")


# --------------------------------------------------------------------------- #
# digest job
# --------------------------------------------------------------------------- #
def run_digests(force_kind: str | None = None) -> list[dict]:
    """Create the daily (>=08:00) and weekly (Sunday >=09:00) digests once per day."""
    out = []
    now = datetime.now()
    today = now.date().isoformat()
    kinds = []
    if force_kind in ("daily", "weekly"):
        kinds = [force_kind]
    else:
        ld = db.last_digest("daily")
        if now.hour >= 8 and (not ld or (ld.get("created_at") or "")[:10] != today):
            kinds.append("daily")
        if now.weekday() == 6 and now.hour >= 9:
            lw = db.last_digest("weekly")
            if not lw or (lw.get("created_at") or "")[:10] != today:
                kinds.append("weekly")
    for kind in kinds:
        state = db.get_state()
        text = logic.digest_text(state, kind)
        sent = notify.send_discord(text)
        did = db.add_digest(kind, text, sent)
        out.append({"id": did, "kind": kind, "text": text, "sent": sent})
    return out


async def digest_loop():
    await asyncio.sleep(5)
    while True:
        try:
            await asyncio.to_thread(run_digests, None)
        except Exception as e:  # noqa: BLE001
            print("[digest] error:", e)
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    task = asyncio.create_task(digest_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Finance Dashboard", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# optional HTTP basic auth (set FIN_USERNAME + FIN_PASSWORD, or FIN_AUTH=user:pass)
# --------------------------------------------------------------------------- #
def _auth_creds() -> tuple[str, str] | None:
    raw = os.environ.get("FIN_AUTH") or ""
    if ":" in raw:
        u, p = raw.split(":", 1)
        if u and p:
            return u, p
    u = os.environ.get("FIN_USERNAME") or ""
    p = os.environ.get("FIN_PASSWORD") or ""
    return (u, p) if u and p else None


@app.middleware("http")
async def basic_auth(request: Request, call_next):
    creds = _auth_creds()
    if not creds or request.url.path == "/healthz":
        return await call_next(request)
    header = request.headers.get("authorization") or ""
    ok = False
    if header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
            user, password = decoded.split(":", 1)
            ok = hmac.compare_digest(user, creds[0]) and hmac.compare_digest(password, creds[1])
        except (ValueError, UnicodeDecodeError):
            ok = False
    if not ok:
        return JSONResponse(
            {"detail": "Authentication required"},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="finance-dashboard"'},
        )
    return await call_next(request)


# --------------------------------------------------------------------------- #
# core state API
# --------------------------------------------------------------------------- #
@app.get("/healthz")
def healthz():
    return {
        "ok": True,
        "time": db.now_iso(),
        "stats": db.db_stats(),
        "ai": bool(ai._api_key()),
        "model": ai.MODEL,
        "discord": bool(os.environ.get("DISCORD_WEBHOOK_URL")),
        "auth": bool(_auth_creds()),
    }


@app.get("/api/state")
def get_state():
    return JSONResponse(db.get_state())


@app.put("/api/state")
async def put_state(request: Request):
    try:
        payload = await request.json()
        db.put_state(payload, backup_dir=DATA_DIR)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"invalid state: {e}") from e
    st = db.db_stats()
    return {"ok": True, "savedAt": db.now_iso(), "tx": st["tx"]}


@app.get("/api/upcoming")
def upcoming(days: int = 30):
    return {"items": logic.upcoming(db.get_state(), days)}


@app.get("/api/metrics")
def metrics():
    return logic.metrics(db.get_state())


@app.post("/api/prices/refresh")
def prices_refresh():
    """Fetch live NAVs/quotes for holdings with a symbol + units. Read-only:
    the client applies the returned values to its state and saves."""
    st = db.get_state()
    items = prices.refresh(st.get("investments") or [])
    return {"items": items, "checkedAt": db.now_iso()}


# --------------------------------------------------------------------------- #
# AI endpoints
# --------------------------------------------------------------------------- #
class AskBody(BaseModel):
    messages: list[dict]


@app.post("/api/ai/ask")
def ai_ask(body: AskBody):
    try:
        return ai.ask(body.messages)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AI error: {e}") from e


class CatBody(BaseModel):
    note: str
    amount: float | None = None


@app.post("/api/ai/categorize")
def ai_categorize(body: CatBody):
    try:
        return ai.categorize(body.note, body.amount)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AI error: {e}") from e


class RuleBody(BaseModel):
    pattern: str
    category: str
    sub: str = ""


@app.post("/api/rules")
def add_rule(body: RuleBody):
    db.upsert_rule(body.pattern, body.category, body.sub)
    return {"ok": True}


@app.post("/api/ai/ingest")
async def ai_ingest(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="file too large (max 15 MB)")
    try:
        text = extract_text(file.filename or "", data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        out = await asyncio.to_thread(ai.ingest_text, text, file.filename or "")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"AI error: {e}") from e
    out["filename"] = file.filename
    out["chars"] = len(text)
    return out


@app.post("/api/ai/digest")
def ai_digest(kind: str = "daily"):
    res = run_digests("weekly" if kind == "weekly" else "daily")
    if not res:
        # force even when one already exists today
        state = db.get_state()
        text = logic.digest_text(state, kind)
        sent = notify.send_discord(text)
        did = db.add_digest(kind, text, sent)
        res = [{"id": did, "kind": kind, "text": text, "sent": sent}]
    return res[0]


@app.get("/api/digests")
def digests(limit: int = 10):
    return {"items": db.list_digests(limit)}


# --------------------------------------------------------------------------- #
# frontend
# --------------------------------------------------------------------------- #
if os.path.isdir(WEB_DIR):
    app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
