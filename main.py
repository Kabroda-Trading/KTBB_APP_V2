# main.py
# ---------------------------------------------------------
# KABRODA SERVER -- stripped 2026-12-05 at Andy's instruction ("take
# everything out except the meta signal alerts; no CME"). What remains:
#   * MetaSignals alerts (Raspberry Pi -> /api/metasignals/alert -> triage
#     -> $500 paper desk, /admin/metasignals);
#   * Core Switch, the Brain's long-term BTC track (core_switch_*.py,
#     Kabroda AI Brain repo ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md);
#   * the plumbing both need: login, users/admin, executor accounts
#     (credentials, mode, kill switches, Live Orders), notifications, and
#     the Brain's read-only API.
# Everything else (Traveler, Gravity, Alt Matrix, CME, the dashboards,
# LTI, session lock, outcome tracker) was removed; its DB tables are left
# in place (create_all never drops), so the history stays readable.
# ---------------------------------------------------------
import os
import json
import hmac
import traceback
import csv
import io
from typing import Any, Dict, Optional
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, HTTPException, Depends, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.templating import Jinja2Templates
from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel

import auth
import core_switch_engine
import metasignals_triage
import metasignals_paper_engine
import metasignals_watcher
import metasignals_radar

from datetime import datetime, timezone

from database import init_db, get_db, UserModel, EmailSubscriber

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


@asynccontextmanager
async def lifespan(app: FastAPI):
    print(">>> BOOTING KABRODA: initializing database schema...")
    init_db()
    try:
        import executor_crypto
        executor_crypto.validate_key_configured()
    except Exception as e:
        # Not a hard crash: the credential routes fail cleanly on their own
        # if used before EXECUTOR_CREDENTIAL_KEY is configured.
        print(f">>> WARNING: executor credential encryption is not configured -- {e}")
    # Core Switch: one daily loop; acts only on accounts with an enabled
    # CoreSwitchConfig AND market_type CORE_SWITCH -- with none, it does nothing.
    app.state.core_switch_task = asyncio.create_task(core_switch_engine.run_core_switch_loop())
    # MetaSignals: advances existing paper positions only (new plans are made
    # inline by POST /api/metasignals/alert). Never touches real capital.
    app.state.metasignals_watch_task = asyncio.create_task(metasignals_watcher.run_metasignals_watch_loop())
    yield
    print(">>> SHUTTING DOWN KABRODA...")
    app.state.core_switch_task.cancel()
    app.state.metasignals_watch_task.cancel()

app = FastAPI(title="Kabroda BattleBox", version="12.0", lifespan=lifespan)

SECRET_KEY = os.getenv("SESSION_SECRET", "kabroda_prod_key_999")

def _bool_env(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None: return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "")
IS_HTTPS = PUBLIC_BASE_URL.startswith("https://")
SESSION_HTTPS_ONLY = _bool_env("SESSION_HTTPS_ONLY", default=IS_HTTPS)

app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    https_only=SESSION_HTTPS_ONLY,
    same_site="lax",
    max_age=86400 * 30  
)

app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))


@app.get("/sw.js")
async def service_worker():
    """PWA build (2026-11-xx) -- served from the root, not /static/sw.js,
    so its default scope covers the whole site. StaticFiles doesn't set
    the Service-Worker-Allowed header needed to widen a /static/-served
    worker's scope to "/" -- serving from root avoids needing that header
    at all, the standard PWA convention."""
    return FileResponse(os.path.join(BASE_DIR, "static", "sw.js"), media_type="application/javascript")

app.include_router(auth.router)
# Read-only API for the Kabroda AI Brain (auditor). GET only, BRAIN_READONLY_API_KEY, fails closed.
import brain_readonly_api
app.include_router(brain_readonly_api.router)

def _template_or_fallback(request: Request, templates: Jinja2Templates, name: str, context: Dict[str, Any]):
    try:
        # Use direct Jinja2 render to avoid Starlette's TemplateResponse cache key bug
        # (Jinja2 3.1.6 uses (name, globals) as cache key, but globals is a dict = unhashable)
        tmpl = templates.env.get_template(name)
        html = tmpl.render(context)
        return HTMLResponse(html)
    except Exception as e:
        return HTMLResponse(f"<h2>System Error: {name}</h2><p>{str(e)}</p>", status_code=500)

def get_user_context(request: Request, db: Session):
    uid = request.session.get(auth.SESSION_KEY)
    base_context = {"request": request}
    
    if not uid: 
        base_context.update({"is_logged_in": False, "is_admin": False})
        return base_context
        
    user = db.query(UserModel).filter(UserModel.id == uid).first()
    base_context.update({
        "is_logged_in": True,
        "is_admin": getattr(user, "is_admin", False) if user else False,
        "username": getattr(user, "username", "Operative") if user else "Operative",
        "email": getattr(user, "email", "") if user else "",
        "user": user
    })
    return base_context


@app.get("/")
async def home(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]:
        return RedirectResponse(url="/login", status_code=303)
    return RedirectResponse(url="/admin/metasignals" if ctx.get("is_admin") else "/admin/executor", status_code=303)


@app.get("/health")
async def health():
    """Render health check -- no auth required."""
    return {"status": "OK", "timestamp": datetime.now(timezone.utc).isoformat()}


# ==============================================================================
# METASIGNALS REALISTIC PAPER TRADING DESK -- Andy directive 2026-10-13
# 09:34 CT, METASIGNALS_TRIAGE_AND_EXECUTION_SPEC.md. A THIRD, fully
# isolated subsystem (Iron Wall, see metasignals_triage.py's own header).
#
# 2026-10-13 (same day, expanded): the spec's own commit `f770ec7`
# ("align webhook endpoint and raw alert schema with running Pi daemon")
# confirmed the REAL Raspberry Pi daemon already moved to a new shape --
# POST /api/metasignals/webhook, raw Discord payload (channel/author/
# content/embeds) instead of pre-parsed fields, auth checked against
# METASIGNALS_SECRET_KEY. This repo's own committed scripts/raspberry_
# pi_alert_forwarder.py was NOT updated in that commit (verified via git
# log before trusting the claim) -- it still sends the OLD pre-parsed
# shape to the OLD /alert path. Both shapes and both env var names are
# supported below (one route, one body model covering both; the old
# path kept as a true alias, not a separate behavior) so this doesn't
# silently break regardless of which script version is actually
# running on Andy's hardware right now.
# ==============================================================================

class MetaSignalsAlertRequest(BaseModel):
    """Covers BOTH payload shapes this subsystem has to accept -- every
    field optional at the Pydantic level; the route itself decides which
    shape it got. NEW (raw webhook, current Pi daemon): channel_id/
    channel_name/message_id/author/content/embeds/created_at -- parsed
    server-side by metasignals_triage.parse_discord_alert(). LEGACY
    (scripts/raspberry_pi_alert_forwarder.py as actually committed in
    this repo): raw_text/source/symbol/side/entry_price/soft_stop/tp1/
    tp2/tp3/timeframe/strategy/timestamp, already pre-parsed."""
    # NEW raw-webhook shape
    channel_id: Optional[str] = None
    channel_name: Optional[str] = None
    message_id: Optional[str] = None
    author: Optional[str] = None
    content: Optional[str] = None
    embeds: Optional[list] = None
    created_at: Optional[str] = None
    # LEGACY pre-parsed shape
    raw_text: Optional[str] = None
    source: Optional[str] = None
    symbol: Optional[str] = None
    side: Optional[str] = None
    entry_price: Optional[float] = None
    soft_stop: Optional[float] = None
    tp1: Optional[float] = None
    tp2: Optional[float] = None
    tp3: Optional[float] = None
    timeframe: Optional[str] = None
    strategy: Optional[str] = None
    timestamp: Optional[str] = None


async def _handle_metasignals_ingest(request: Request, body: MetaSignalsAlertRequest, db: Session):
    """Shared handler for both POST /api/metasignals/webhook and its
    alias POST /api/metasignals/alert -- genuinely one behavior under
    two paths, not two different routes, matching the spec's own
    "(alias: POST /api/metasignals/alert)" framing (section 6A).

    Auth: X-Kabroda-Secret checked against METASIGNALS_SECRET_KEY first,
    falling back to METASIGNALS_INGEST_SECRET if that's unset -- the
    spec's own explicit fallback order (section 6A), not a guess; same
    hmac.compare_digest, fail-closed-if-both-unset pattern as every
    other secret-header route in this file.

    Saves the raw payload to MetaSignalsRawAlert UNCONDITIONALLY, before
    any parsing is attempted -- zero data loss even if neither shape
    below matches (e.g. ordinary channel chatter the Pi forwarded, or a
    future schema change this code doesn't understand yet)."""
    secret = request.headers.get("X-Kabroda-Secret", "")
    expected = os.getenv("METASIGNALS_SECRET_KEY") or os.getenv("METASIGNALS_INGEST_SECRET") or ""
    if not expected or not hmac.compare_digest(secret, expected):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    payload = body.model_dump()
    from database import MetaSignalsRawAlert as _MetaSignalsRawAlert
    raw = _MetaSignalsRawAlert(
        channel_id=payload.get("channel_id"), channel_name=payload.get("channel_name"),
        message_id=payload.get("message_id"), author=payload.get("author"),
        content=payload.get("content") or payload.get("raw_text"),
        embeds_json=json.dumps(payload["embeds"]) if payload.get("embeds") else None,
    )
    db.add(raw)
    # 2026-10-16 (CC_WORK_ORDER_METASIGNALS_DEDUP_AND_DESK_ALIGNMENT.md):
    # commit immediately, not just flush -- this function's own docstring
    # already claimed "zero data loss" for the raw row, but that wasn't
    # actually true until now: everything below this point shared ONE
    # transaction with this insert, so a later DB-level conflict (the new
    # per-symbol unique index on metasignals_paper_orders, see database.py's
    # init_db()) forcing a rollback would have taken this row down with it.
    db.commit()
    raw_id = raw.id

    alert = metasignals_triage.parse_discord_alert(payload.get("content"), payload.get("embeds"))
    if alert is None and payload.get("symbol") and payload.get("entry_price") is not None and payload.get("soft_stop") is not None:
        # LEGACY pre-parsed shape -- the committed Pi script's own contract.
        alert = {
            "symbol": payload["symbol"], "side": payload.get("side") or "BUY",
            "entry_price": payload["entry_price"], "soft_stop": payload["soft_stop"],
            "tp1": payload.get("tp1"), "tp2": payload.get("tp2"), "tp3": payload.get("tp3"),
            "timeframe": payload.get("timeframe"), "strategy": payload.get("strategy"),
            "raw_text": payload.get("raw_text"),
        }
    if alert is None:
        return JSONResponse({"status": "ok", "raw_id": raw_id, "parsed": False})

    try:
        verdict = await metasignals_triage.evaluate_alert(alert, db=db)
    except Exception as e:
        print(f"[METASIGNALS] triage evaluation failed: {e}")
        traceback.print_exc()
        return JSONResponse({"status": "error", "raw_id": raw_id, "parsed": True, "error": str(e)}, status_code=500)

    from database import MetaSignalsPlan as _MetaSignalsPlan
    plan = _MetaSignalsPlan(
        raw_alert_id=raw_id, symbol=alert["symbol"], side=alert.get("side", "BUY"),
        strategy=alert.get("strategy"), timeframe=alert.get("timeframe"), raw_text=alert.get("raw_text"),
        alert_price=alert["entry_price"], alert_soft_stop=alert["soft_stop"],
        alert_tp1=alert.get("tp1"), alert_tp2=alert.get("tp2"), alert_tp3=alert.get("tp3"),
        alert_timestamp=payload.get("timestamp") or payload.get("created_at"),
        btc_daily_close=verdict.get("btc_daily_close"), btc_sma200=verdict.get("btc_sma200"),
        asset_daily_close=verdict.get("asset_daily_close"), asset_sma200=verdict.get("asset_sma200"),
        asset_ema55=verdict.get("asset_ema55"), rsi_4h=verdict.get("rsi_4h"),
        live_price_at_alert=verdict.get("live_price_at_alert"), extension_r=verdict.get("extension_r"),
        funding_rate=verdict.get("funding_rate"), atr14_4h=verdict.get("atr14_4h"),
        entry_mode=verdict.get("entry_mode"), hard_stop=verdict.get("hard_stop"),
        risk_usd=verdict.get("risk_usd", 50.0), position_size=verdict.get("position_size"),
        tp1_price=verdict.get("tp1_price"), tp2_price=verdict.get("tp2_price"),
        triage_verdict=verdict["verdict"], triage_reason=verdict["reason"],
        status="APPROVED" if verdict["verdict"] == "YES" else "REJECTED",
    )
    db.add(plan)
    # Committed immediately (not just flushed) for the same reason as the
    # raw row above -- plan_id must stay valid/durable even if the order-
    # creation step below hits the per-symbol unique-index race guard and
    # has to roll back. Only the order-creation attempt below is its own
    # separate transaction now.
    db.commit()
    plan_id = plan.id

    if verdict["verdict"] == "YES":
        try:
            metasignals_paper_engine.open_paper_trade(db, plan)
            db.commit()
        except IntegrityError as e:
            # EXPECTED, not a bug: the partial unique index on
            # metasignals_paper_orders(symbol) (database.py's init_db())
            # is the real backstop against the exact race the fast-path
            # per-symbol SELECT in metasignals_triage.evaluate_alert()
            # cannot fully close by itself -- two near-simultaneous
            # webhooks for the same symbol can both pass that SELECT
            # before either one's order is committed (separate per-
            # request sessions; verified directly against the real
            # LINKUSDT incident, 43ms apart, before any of this was
            # built). This is that backstop actually firing -- roll back
            # just the half-open order attempt (the plan row above is
            # already safely committed) and correct the plan to show
            # what really happened.
            db.rollback()
            print(f"[METASIGNALS] per-symbol unique-index race guard fired for plan {plan_id}: {e}")
            plan = db.query(_MetaSignalsPlan).filter_by(id=plan_id).first()
            plan.triage_verdict = "NO"
            plan.triage_reason = "VETO_ALREADY_OPEN_POSITION"
            plan.status = "REJECTED"
            db.commit()
            return JSONResponse({
                "status": "ok", "raw_id": raw_id, "parsed": True,
                "verdict": "NO", "reason": "VETO_ALREADY_OPEN_POSITION", "plan_id": str(plan_id),
            })
        except Exception as e:
            db.rollback()
            print(f"[METASIGNALS] open_paper_trade failed for plan {plan_id}: {e}")
            traceback.print_exc()
            plan = db.query(_MetaSignalsPlan).filter_by(id=plan_id).first()
            plan.status = "ERROR"
            db.commit()

    return JSONResponse({
        "status": "ok", "raw_id": raw_id, "parsed": True,
        "verdict": verdict["verdict"], "reason": verdict["reason"], "plan_id": str(plan_id),
    })


@app.post("/api/metasignals/webhook")
async def api_metasignals_webhook(request: Request, body: MetaSignalsAlertRequest, db: Session = Depends(get_db)):
    return await _handle_metasignals_ingest(request, body, db)


@app.post("/api/metasignals/alert")
async def api_metasignals_alert(request: Request, body: MetaSignalsAlertRequest, db: Session = Depends(get_db)):
    """True alias of POST /api/metasignals/webhook -- kept so the
    committed scripts/raspberry_pi_alert_forwarder.py (still pointed at
    this path by default) keeps working unmodified."""
    return await _handle_metasignals_ingest(request, body, db)


@app.get("/api/metasignals/snapshot")
async def api_metasignals_snapshot(db: Session = Depends(get_db)):
    """Public, no login -- this is a $500 PAPER account, not real
    capital or any real user's position, strictly less sensitive than
    the already-public Traveler/Alt Matrix real-money radar feeds above.
    Same graceful-degradation wrapping as every other radar route in
    this file."""
    try:
        return JSONResponse(metasignals_radar.get_public_snapshot(db))
    except Exception as e:
        print(f"[RADAR] metasignals-snapshot failed: {e}")
        return JSONResponse({"ok": False, "error": str(e), "account": None, "positions": [], "trade_history": [], "recent_triage": []})


@app.get("/api/metasignals/audit")
async def api_metasignals_audit(limit: int = 20, db: Session = Depends(get_db)):
    """Public, no login -- same reasoning as the snapshot route above
    (paper account, nothing real-money or user-identifying). 2026-10-13,
    DeepSeek/Kabroda AI Brain request (relayed via Andy): lets any
    evaluation session in that separate workspace pull recent alerts +
    full triage detail directly, to cross-examine what the site decided
    without needing an admin login. `limit` is clamped to [1, 100] --
    never an unbounded dump regardless of what's requested."""
    limit = max(1, min(int(limit), 100))
    try:
        return JSONResponse(metasignals_radar.get_audit_log(db, limit))
    except Exception as e:
        print(f"[RADAR] metasignals-audit failed: {e}")
        return JSONResponse({"ok": False, "error": str(e), "alerts": []})


@app.get("/api/metasignals/admin-status")
async def api_metasignals_admin_status(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    """Admin-only. Full ledger + full pillar-detail triage + webhook
    health, feeding the enhanced MetaSignals Desk page --
    metasignals_radar.get_admin_status() was already fully built but
    had ZERO route exposing it anywhere; confirmed via grep, 2026-11-05."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    try:
        return JSONResponse(metasignals_radar.get_admin_status(db, days=days))
    except Exception as e:
        print(f"[RADAR] metasignals-admin-status failed: {e}")
        return JSONResponse({"ok": False, "error": str(e), "account": None, "orders": [], "recent_triage": [], "ledger": []})


class MetaSignalsConfigRequest(BaseModel):
    execution_mode: str
    linked_account_id: Optional[int] = None


_METASIGNALS_VALID_EXECUTION_MODES = ("PAPER", "SUBACCOUNT_DRY_RUN", "SUBACCOUNT_LIVE")


@app.post("/api/metasignals/config")
async def api_metasignals_config(request: Request, body: MetaSignalsConfigRequest, db: Session = Depends(get_db)):
    """Admin-only. Persists the execution-mode dropdown's selection onto
    the singleton paper account -- spec section 6C. IMPORTANT: this
    route only stores the preference. SUBACCOUNT_DRY_RUN/SUBACCOUNT_LIVE
    do NOT yet route any order anywhere real -- see MetaSignalsPaperAccount's
    own class docstring (database.py) and metasignals_paper_engine.py's
    header for why wiring real sub-account execution is being treated as
    a separate, far higher-stakes build that needs its own explicit
    authorization, not something to bundle silently into this toggle."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    if body.execution_mode not in _METASIGNALS_VALID_EXECUTION_MODES:
        return JSONResponse({"ok": False, "error": f"execution_mode must be one of {_METASIGNALS_VALID_EXECUTION_MODES}"}, status_code=400)

    account = metasignals_paper_engine.get_or_init_paper_account(db)
    account.execution_mode = body.execution_mode
    account.linked_account_id = body.linked_account_id
    db.commit()
    return JSONResponse({
        "ok": True, "execution_mode": account.execution_mode, "linked_account_id": account.linked_account_id,
        "note": "SUBACCOUNT_DRY_RUN/SUBACCOUNT_LIVE are stored but not yet wired to real execution -- trades still simulate as paper." if body.execution_mode != "PAPER" else None,
    })


@app.post("/api/metasignals/orders/{order_id}/cancel")
async def api_metasignals_cancel_order(order_id: int, request: Request, db: Session = Depends(get_db)):
    """Admin-only. Voids a still-open MetaSignalsPaperOrder -- built
    2026-10-16 (CC_WORK_ORDER_METASIGNALS_DEDUP_AND_DESK_ALIGNMENT.md
    Part C) for the real LINKUSDT double-fill incident (two plans
    approved 43ms apart via a Discord multi-channel cross-post,
    independently confirmed against this site's own live /api/
    metasignals/audit + /api/metasignals/snapshot before anything was
    built). A real route + metasignals_paper_engine.cancel_order(),
    not a one-off script someone has to run by hand against production --
    reusable for any future false start.

    After voiding, re-runs init_db() -- idempotent, safe to call
    repeatedly (database.py's own docstring on it) -- so the per-symbol
    unique index on metasignals_paper_orders (blocked until this exact
    kind of duplicate is gone) gets created in this SAME request, with
    no separate deploy or restart needed."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)

    from database import MetaSignalsPaperOrder as _MetaSignalsPaperOrder, MetaSignalsPaperAccount as _MetaSignalsPaperAccount
    order = db.query(_MetaSignalsPaperOrder).filter_by(id=order_id).first()
    if order is None:
        return JSONResponse({"ok": False, "error": "Order not found."}, status_code=404)
    if order.state not in ("PENDING_LIMIT", "OPEN", "HALF_CLOSED_BE"):
        return JSONResponse({"ok": False, "error": f"Order is already in a terminal state ({order.state}) -- nothing to cancel."}, status_code=400)

    account = db.query(_MetaSignalsPaperAccount).filter_by(id=order.account_id).first()
    metasignals_paper_engine.cancel_order(db, account, order, reason="admin cancel via /admin/metasignals")
    db.commit()

    try:
        init_db()
    except Exception as e:
        print(f"[METASIGNALS] post-cancel init_db() retry failed: {e}")

    return JSONResponse({"ok": True, "order_id": order.id, "state": order.state, "cash_balance": account.cash_balance})


@app.get("/admin/metasignals")
async def page_metasignals_desk(request: Request, db: Session = Depends(get_db)):
    """Renders the MetaSignals dashboard. Admin-only (not merely
    is_logged_in, unlike /admin/executor) -- this is a single global
    singleton paper desk fed by Andy's own Raspberry Pi, not a per-user
    feature with its own isolation model the way Executor accounts are;
    there is no "owner" to scope a shared view to."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return RedirectResponse("/login", status_code=303)
    if not ctx.get("is_admin"):
        return HTMLResponse("<h2>Admin only.</h2>", status_code=403)
    from database import ExecutorAccount as _ExecutorAccount
    ctx["executor_accounts"] = db.query(_ExecutorAccount).order_by(_ExecutorAccount.id).all()
    return _template_or_fallback(request, templates, "metasignals_desk.html", ctx)

# ---------------------------------------------------------
# KB Alerts (2026-12-05, Andy): TradingView webhook -> saved row -> one Telegram message -> /alerts page with a
# tap-for-details card per setup. Logic and setup cards: kb_alerts.py.
# ---------------------------------------------------------
@app.post("/api/kb/alerts/in/{token}")
async def api_kb_alert_in(token: str, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    import kb_alerts
    from database import KbAlert as _KbAlert
    ok = kb_alerts.token_ok(token)
    if ok is None:
        return JSONResponse({"ok": False, "error": "KB alerts not configured"}, status_code=503)
    if not ok:
        return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
    body = await request.body()
    if len(body) > kb_alerts.MAX_BODY:
        return JSONResponse({"ok": False, "error": "too large"}, status_code=413)
    raw = body.decode("utf-8", errors="replace")
    row = _KbAlert(raw=raw, **kb_alerts.parse(raw))
    db.add(row)
    db.commit()
    db.refresh(row)
    link = (PUBLIC_BASE_URL.rstrip("/") or "") + f"/alerts?id={row.id}"
    background.add_task(kb_alerts.send_telegram_for, row.id, link)
    return JSONResponse({"ok": True, "id": row.id})


@app.get("/api/kb/alerts")
async def api_kb_alerts_list(request: Request, after_id: int = 0, limit: int = 200, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    import kb_alerts
    from database import KbAlert as _KbAlert
    limit = max(1, min(int(limit), 500))
    q = db.query(_KbAlert)
    if after_id:
        q = q.filter(_KbAlert.id > after_id)
    rows = q.order_by(_KbAlert.id.desc()).limit(limit).all()
    return JSONResponse({"ok": True, "alerts": [kb_alerts.row_dict(r) for r in rows]})


@app.get("/alerts")
async def page_kb_alerts(request: Request, db: Session = Depends(get_db)):
    """Admin-only: one global feed of Andy's own TradingView alerts (same reasoning as /admin/metasignals)."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return RedirectResponse("/login", status_code=303)
    if not ctx.get("is_admin"):
        return HTMLResponse("<h2>Admin only.</h2>", status_code=403)
    import kb_alerts
    ctx["cards_json"] = json.dumps(kb_alerts.all_cards())
    ctx["kb_configured"] = bool(os.getenv(kb_alerts.ENV_TOKEN))
    ctx["kb_telegram"] = bool(kb_alerts.telegram_enabled() and kb_alerts.telegram_chat_id() and os.getenv("TELEGRAM_BOT_TOKEN"))
    return _template_or_fallback(request, templates, "kb_alerts.html", ctx)


@app.post("/api/admin/test-notify")
async def api_admin_test_notify(request: Request, db: Session = Depends(get_db)):
    """
    Fires one test admin email via notify.send_admin_email(), using the
    real SMTP_* env vars already resolved in this running process (no
    credentials pass through the browser or this endpoint). Admin only.
    Used to confirm the 4H/1H candidate open/close email path is wired
    correctly before relying on it in production.
    """
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    import notify
    ok = await asyncio.to_thread(
        notify.send_admin_email,
        "KABRODA NOTIFY TEST",
        "This is a test send from /api/admin/test-notify. If you received "
        "this, the SMTP notification path for 4H/1H candidate open/close "
        "emails is confirmed working end to end.",
    )
    return JSONResponse({
        "ok": ok,
        "smtp_host": notify.SMTP_HOST,
        "smtp_port": notify.SMTP_PORT,
        "smtp_user_configured": bool(notify.SMTP_USER),
        "smtp_dest_configured": bool(notify.SMTP_DEST),
    })


# ==============================================================================
# EXECUTOR BOT ADMIN API -- Andy's request, design settled over a multi-day
# conversation with DeepSeek (Kabroda AI Brain repo AGENT_LOG.md,
# 2026-09-04). Stage 1 (DRY-RUN) routes are a thin surface: read DB state,
# write control flags, never import executor_bitunix_client.py, never
# call executor_accounts.get_decrypted_credentials() directly.
#
# Stage 2 (2026-09-05) added the tiny order mechanism test (REAL MONEY,
# routed through executor_mechanism_test.py) -- removed 2026-09-23 (V2
# Crown retirement, Andy's ruling: retire alongside V2). The persistent
# ExecutorGlobalConfig.live_orders_enabled flag + per-call confirmation
# phrase pattern it introduced stays as shared infrastructure below.
# ==============================================================================

from database import (
    ExecutorAccount as _ExecutorAccount, ExecutorAuditLog as _ExecutorAuditLog,
    ExecutorGlobalConfig as _ExecutorGlobalConfig,
    CoreSwitchConfig as _CoreSwitchConfig, CoreSwitchDay as _CoreSwitchDay,
)
import executor_accounts as _executor_accounts
import executor_control as _executor_control


# Stage 2 (2026-09-05) real-money confirm phrase -- kept for the shared
# live-orders global gate below. The tiny-test-specific confirm phrases
# (place/partial-close/move-sl/flash-close/resting-t1-limit/concurrent-
# t1-t3-limits) were removed 2026-09-23 along with the routes that used
# them -- see that removal comment further down.
_CONFIRM_ENABLE_LIVE_ORDERS = "CONFIRM ENABLE LIVE ORDERS"


def _executor_owner_or_admin(ctx: Dict[str, Any], account: Optional["_ExecutorAccount"]) -> bool:
    # 2026-09-07, Andy's explicit instruction (stagnant-surface sweep):
    # full mutual isolation between users on the executor domain -- "I
    # don't wanna be able to see his stuff, he doesn't care about mine."
    # The account LIST route already had zero admin bypass (2026-09-05,
    # same reasoning) -- this brought every individual account's detail/
    # action routes (credentials, mode, sizing, kill switch, mechanism
    # test) into agreement with that, rather than leaving an inconsistent
    # back door on one side and not the other. `is_admin` still governs
    # everything ELSE on the site (account creation's user picker, other
    # admin-only pages) -- this function is executor-account-ownership
    # specific, not a general admin check.
    user = ctx.get("user")
    return bool(account and user and account.user_id == getattr(user, "id", None))


class ExecutorCreateAccountRequest(BaseModel):
    # 2026-09-07: user_id now optional. Self-service creators (see the
    # route) never need to send it -- it's forced to their own id
    # server-side. Only an admin using the "create for someone else"
    # picker needs to pass a different id.
    user_id: Optional[int] = None
    label: str
    exchange: str = "bitunix"


class ExecutorSetCredentialsRequest(BaseModel):
    api_key: str
    api_secret: str


class ExecutorKillSwitchRequest(BaseModel):
    reason: Optional[str] = None

class CoreSwitchConfigRequest(BaseModel):
    """Omitted fields stay unchanged. enabled=True on an account not yet
    dedicated to Core Switch needs confirm="DEDICATE": it sets the account's
    market_type to CORE_SWITCH, which takes it out of the Traveler
    (executor_engine._process_traveler_account). allocation_usd can only
    change while the system is flat (it resets the book and its high-water
    mark). add_funds_usd records new money moved into this account at any
    time: it raises the allocation (money put in), the book and the high-water
    mark by that amount, so the next entry uses it and a deposit never counts
    as profit or hides a drawdown. resume=True clears a drawdown pause."""
    enabled: Optional[bool] = None
    allocation_usd: Optional[float] = None
    add_funds_usd: Optional[float] = None
    drawdown_pause_pct: Optional[float] = None
    resume: Optional[bool] = None
    confirm: Optional[str] = None

class ExecutorModeChangeRequest(BaseModel):
    mode: str
    confirm: Optional[str] = None

class ExecutorLiveOrdersEnableRequest(BaseModel):
    reason: str
    confirm: str



def _serialize_account(account: "_ExecutorAccount", db: Session) -> Dict[str, Any]:
    # Credential fields are NEVER included, on purpose -- not even masked.
    cs = db.query(_CoreSwitchConfig).filter_by(account_id=account.id).first()
    return {
        "id": account.id, "user_id": account.user_id, "label": account.label,
        "exchange": account.exchange, "market_type": account.market_type,
        "mode": account.mode, "is_active": account.is_active,
        "kill_switch_engaged": account.kill_switch_engaged,
        "kill_switch_reason": account.kill_switch_reason,
        "has_credentials": bool(account.api_key_encrypted),
        "credential_set_at": account.credential_set_at.isoformat() if account.credential_set_at else None,
        # The LIVE gate (executor_accounts.set_account_mode): a Core Switch
        # allocation must be saved before an account can go LIVE.
        "core_switch_allocation_usd": cs.allocation_usd if cs is not None else None,
    }


@app.get("/api/executor/accounts")
async def api_executor_list_accounts(request: Request, db: Session = Depends(get_db)):
    # 2026-09-05: deliberately NO admin bypass here, on Andy's own explicit
    # request -- each real user (his own account, "Gross Monkey"'s own
    # separate account) runs an independent real exchange account, and
    # seeing everyone's mixed together by default is a real risk of
    # confusing/misclicking on the wrong one's real money.
    # UPDATE 2026-09-07: the emergency-intervention exception this comment
    # used to describe is GONE -- _executor_owner_or_admin() no longer has
    # an is_admin bypass at all (see that function's own comment). Full
    # mutual isolation now applies at BOTH the list level (here) and every
    # individual account-scoped route. is_admin grants zero visibility or
    # action on another user's executor account, even between two admins.
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Login required."}, status_code=403)
    accounts = db.query(_ExecutorAccount).filter(
        _ExecutorAccount.user_id == ctx["user"].id
    ).order_by(_ExecutorAccount.id).all()
    return JSONResponse({"ok": True, "accounts": [_serialize_account(a, db) for a in accounts]})


@app.post("/api/executor/accounts")
async def api_executor_create_account(request: Request, body: ExecutorCreateAccountRequest, db: Session = Depends(get_db)):
    # 2026-09-07: self-service creation, per Andy's explicit ask -- each
    # user ("Gross Monkey" included) should be able to walk in and link
    # up their OWN exchange account without needing an admin to do it
    # for them, the same way Andy set his own up. Any logged-in user may
    # create an account for THEMSELVES (user_id forced to their own id,
    # ignoring whatever the client sent, if anything). An admin may still
    # create one on behalf of a specific other user (the roster picker in
    # executor_admin.html) by passing a different user_id -- kept for
    # onboarding help, not required for a user to get started.
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Login required."}, status_code=403)
    target_user_id = ctx["user"].id
    if body.user_id is not None and body.user_id != ctx["user"].id:
        if not ctx.get("is_admin"):
            return JSONResponse({"ok": False, "error": "Only an admin can create an account for another user."}, status_code=403)
        target_user_id = body.user_id
    account = _executor_accounts.create_account(db, user_id=target_user_id, label=body.label, exchange=body.exchange, created_by=ctx.get("email"))
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.post("/api/executor/accounts/{account_id}/credentials")
async def api_executor_set_credentials(account_id: int, request: Request, body: ExecutorSetCredentialsRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    _executor_accounts.set_credentials(db, account, body.api_key, body.api_secret, set_by=ctx.get("email") or "unknown")
    db.commit()
    # Response NEVER echoes the submitted value -- confirmation only.
    return JSONResponse({"ok": True, "credential_set_at": account.credential_set_at.isoformat()})



@app.post("/api/executor/accounts/{account_id}/test-connection")
async def api_executor_test_connection(account_id: int, request: Request, db: Session = Depends(get_db)):
    """Three REAL, READ-ONLY Bitunix calls that prove the signing chain and
    credentials work, with zero financial risk; each reported on its own.
    No order is ever placed by this route. get_leverage_and_margin_mode
    shows whether BTCUSDT is 1x ISOLATION, which Core Switch requires."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    if (account.exchange or "").strip().lower() != "bitunix":
        return JSONResponse({"ok": False, "error": "Only Bitunix accounts are supported."}, status_code=400)

    api_key, api_secret = _executor_accounts.get_decrypted_credentials(account)
    if not api_key or not api_secret:
        return JSONResponse({"ok": False, "error": "No credentials set on this account yet."}, status_code=400)

    import executor_bitunix_client
    client = executor_bitunix_client.BitunixClient(api_key, api_secret)
    checks = {}
    for name, coro in (
        ("get_balance", client.get_balance()),
        ("get_leverage_and_margin_mode", client.get_leverage_and_margin_mode("BTCUSDT")),
        ("get_trading_pairs", client.get_trading_pairs("BTCUSDT")),
    ):
        try:
            checks[name] = {"ok": True, "response": await coro}
        except Exception as e:
            checks[name] = {"ok": False, "error": str(e)}

    all_ok = all(c["ok"] for c in checks.values())
    _executor_accounts.write_audit(
        db, "CONNECTION_TESTED" if all_ok else "ERROR",
        f"verify-auth {'succeeded' if all_ok else 'partially or fully failed'} for account {account.id}",
        account_id=account.id, actor=ctx.get("email") or "unknown", detail=checks,
    )
    db.commit()
    return JSONResponse({"ok": all_ok, "checks": checks})


@app.post("/api/executor/accounts/{account_id}/mode")
async def api_executor_set_account_mode(account_id: int, request: Request, body: ExecutorModeChangeRequest, db: Session = Depends(get_db)):
    # 2026-09-07 -- until this route existed, NOTHING could ever set an
    # account's mode to LIVE (see executor_accounts.set_account_mode()'s
    # own docstring). The confirm-phrase check for DRY_RUN->LIVE lives in
    # that function, not duplicated here -- one place owns the phrase.
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    try:
        _executor_accounts.set_account_mode(db, account, body.mode, by=ctx.get("email") or "unknown", confirm=body.confirm)
    except ValueError as e:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})

def _core_switch_config_dict(cfg: Optional["_CoreSwitchConfig"], account: "_ExecutorAccount") -> Dict[str, Any]:
    keys = ["enabled", "allocation_usd", "drawdown_pause_pct", "paused", "paused_reason", "book_equity_usd",
            "high_water_usd", "position_qty", "position_entry_price", "position_id"]
    d = {k: (getattr(cfg, k) if cfg is not None else None) for k in keys}
    if cfg is None:
        d.update(enabled=False, drawdown_pause_pct=0.40, paused=False)
    d.update(account_id=account.id, account_mode=account.mode, market_type=account.market_type,
             dedicated=(account.market_type or "") == core_switch_engine.MARKET_TYPE)
    return d


def _core_switch_day_dict(r: "_CoreSwitchDay") -> Dict[str, Any]:
    return {k: getattr(r, k) for k in ("day_key", "mode", "close_prev", "sma50_prev", "prev_mode", "action", "status",
                                       "account_mode", "qty", "fill_price", "exchange_order_id", "fee_usd",
                                       "mark_equity_usd", "attempts", "note")}


@app.get("/api/executor/accounts/{account_id}/core-switch-config")
async def api_executor_get_core_switch_config(account_id: int, request: Request, db: Session = Depends(get_db)):
    """Core Switch config plus the last 30 daily rows. Read-only: never creates a row."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    cfg = db.query(_CoreSwitchConfig).filter_by(account_id=account_id).first()
    days = db.query(_CoreSwitchDay).filter_by(account_id=account_id).order_by(_CoreSwitchDay.day_key.desc()).limit(30).all()
    return JSONResponse({"ok": True, "config": _core_switch_config_dict(cfg, account),
                         "days": [_core_switch_day_dict(r) for r in days]})


@app.post("/api/executor/accounts/{account_id}/core-switch-config")
async def api_executor_set_core_switch_config(account_id: int, request: Request, body: CoreSwitchConfigRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    by = ctx.get("email") or "unknown"
    cfg = db.query(_CoreSwitchConfig).filter_by(account_id=account_id).first()
    if cfg is None:
        cfg = _CoreSwitchConfig(account_id=account_id, enabled=False, drawdown_pause_pct=0.40, paused=False)
        db.add(cfg)
        db.flush()
    flat = not (cfg.position_qty or 0) > 0

    def _err(msg: str):
        db.rollback()
        return JSONResponse({"ok": False, "error": msg}, status_code=400)

    if body.allocation_usd is not None:
        if body.allocation_usd <= 0:
            return _err("allocation_usd must be above 0.")
        if not flat:
            return _err("Core Switch holds a position; the allocation can only change while it is flat.")
        cfg.allocation_usd = float(body.allocation_usd)
        cfg.book_equity_usd = cfg.allocation_usd
        cfg.high_water_usd = cfg.allocation_usd
    if body.add_funds_usd is not None:
        if body.allocation_usd is not None:
            return _err("Set the allocation or add funds, not both at once.")
        if body.add_funds_usd <= 0:
            return _err("add_funds_usd must be above 0.")
        if not cfg.allocation_usd:
            return _err("Set allocation_usd before adding funds.")
        amt = float(body.add_funds_usd)
        cfg.allocation_usd = cfg.allocation_usd + amt
        if cfg.book_equity_usd is not None:
            cfg.book_equity_usd = cfg.book_equity_usd + amt
        if cfg.high_water_usd is not None:
            cfg.high_water_usd = cfg.high_water_usd + amt
    if body.drawdown_pause_pct is not None:
        if not (0.05 <= body.drawdown_pause_pct <= 0.90):
            return _err("drawdown_pause_pct must be between 0.05 and 0.90.")
        cfg.drawdown_pause_pct = float(body.drawdown_pause_pct)
    if body.resume:
        cfg.paused, cfg.paused_reason, cfg.paused_at = False, None, None
        cfg.high_water_usd = None   # re-measured from the next mark, so a resume does not re-pause at once
    if body.enabled is not None:
        if body.enabled:
            if (account.exchange or "").strip().lower() != "bitunix" or (account.market_type or "") == "CME_FUTURES":
                return _err("Core Switch runs only on a Bitunix crypto account.")
            if not cfg.allocation_usd:
                return _err("Set allocation_usd before enabling Core Switch.")
            if (account.market_type or "") != core_switch_engine.MARKET_TYPE:
                if (body.confirm or "") != "DEDICATE":
                    return _err('Enabling dedicates this account to Core Switch and takes it out of the Traveler. '
                                'Send confirm="DEDICATE" to proceed.')
                account.market_type = core_switch_engine.MARKET_TYPE
        cfg.enabled = bool(body.enabled)
    _executor_accounts.write_audit(db, "CORE_SWITCH_CONFIG", f"Core Switch config changed by {by}", account_id=account.id,
                                   actor=by, detail=body.model_dump(exclude_none=True))
    db.commit()
    return JSONResponse({"ok": True, "config": _core_switch_config_dict(cfg, account)})

@app.post("/api/executor/accounts/{account_id}/kill-switch")
async def api_executor_engage_kill_switch(account_id: int, request: Request, body: ExecutorKillSwitchRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    _executor_accounts.engage_kill_switch(db, account, reason=body.reason or "manual", by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.post("/api/executor/accounts/{account_id}/kill-switch/release")
async def api_executor_release_kill_switch(account_id: int, request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    _executor_accounts.release_kill_switch(db, account, by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.post("/api/executor/accounts/{account_id}/deactivate")
async def api_executor_deactivate_account(account_id: int, request: Request, db: Session = Depends(get_db)):
    """2026-09-26, Andy's own request: a way to remove an account he set
    up and no longer wants from his view without destroying its history.
    Soft-delete -- is_account_tradeable() (executor_accounts.py) already
    checks is_active before even the kill switch, so this alone makes the
    account permanently untradeable. Reversible via the paired /reactivate
    route below; the row and any linked ExecutorOrder history stay intact."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    _executor_accounts.deactivate_account(db, account, by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.post("/api/executor/accounts/{account_id}/reactivate")
async def api_executor_reactivate_account(account_id: int, request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    _executor_accounts.reactivate_account(db, account, by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.post("/api/executor/global-kill-switch")
async def api_executor_engage_global_kill_switch(request: Request, body: ExecutorKillSwitchRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    _executor_control.engage_global_kill_switch(db, reason=body.reason or "manual", by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/api/executor/global-kill-switch/release")
async def api_executor_release_global_kill_switch(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    _executor_control.release_global_kill_switch(db, by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True})

@app.get("/api/executor/audit-log")
async def api_executor_audit_log(request: Request, db: Session = Depends(get_db), account_id: Optional[int] = None, limit: int = 200):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Login required."}, status_code=403)
    q = db.query(_ExecutorAuditLog)
    if account_id is not None:
        account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
        if account is None or not _executor_owner_or_admin(ctx, account):
            return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
        q = q.filter(_ExecutorAuditLog.account_id == account_id)
    else:
        # No per-ACCOUNT admin bypass here (2026-09-05, same reasoning as
        # api_executor_list_accounts) -- without an explicit account_id,
        # this scopes to the logged-in user's own accounts, admin
        # included. Exception, deliberately kept: GLOBAL events
        # (account_id IS NULL -- global kill switch, live-orders enable/
        # disable) are admin-only ACTIONS in the first place, not another
        # user's private trade data, so admin still sees those here.
        owned_ids = [a.id for a in db.query(_ExecutorAccount).filter_by(user_id=ctx["user"].id).all()]
        if ctx.get("is_admin"):
            q = q.filter(or_(_ExecutorAuditLog.account_id.in_(owned_ids), _ExecutorAuditLog.account_id.is_(None)))
        else:
            q = q.filter(_ExecutorAuditLog.account_id.in_(owned_ids)) if owned_ids else q.filter(_ExecutorAuditLog.id.is_(None))
    rows = q.order_by(_ExecutorAuditLog.id.desc()).limit(min(limit, 1000)).all()
    return JSONResponse({"ok": True, "audit_log": [{
        "id": r.id, "occurred_at": r.occurred_at.isoformat() if r.occurred_at else None,
        "account_id": r.account_id, "trade_plan_id": r.trade_plan_id, "executor_order_id": r.executor_order_id,
        "event_type": r.event_type, "actor": r.actor, "message": r.message,
    } for r in rows]})

# ------------------------------------------------------------------ live orders global gate (Stage 2, 2026-09-05)

@app.get("/api/executor/global-config")
async def api_executor_global_config(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Login required."}, status_code=403)
    # Read-only -- never creates the singleton row on a GET.
    cfg = db.query(_ExecutorGlobalConfig).filter_by(config_key="executor_global").first()
    return JSONResponse({
        "ok": True,
        "global_kill_switch_engaged": bool(cfg.global_kill_switch_engaged) if cfg else False,
        "live_orders_enabled": bool(cfg.live_orders_enabled) if cfg else False,
    })


@app.post("/api/executor/live-orders/enable")
async def api_executor_enable_live_orders(request: Request, body: ExecutorLiveOrdersEnableRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    if body.confirm != _CONFIRM_ENABLE_LIVE_ORDERS:
        return JSONResponse({"ok": False, "error": f"confirm phrase must be exactly {_CONFIRM_ENABLE_LIVE_ORDERS!r}"}, status_code=400)
    _executor_control.enable_live_orders(db, reason=body.reason, by=ctx.get("email") or "unknown")
    _executor_accounts.write_audit(db, "LIVE_ORDERS_ENABLED", f"live orders enabled -- {body.reason}", actor=ctx.get("email"))
    db.commit()
    return JSONResponse({"ok": True})


@app.post("/api/executor/live-orders/disable")
async def api_executor_disable_live_orders(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    # No confirm phrase needed to turn this OFF -- matches the existing
    # release-kill-switch precedent (disabling never needs extra friction).
    _executor_control.disable_live_orders(db, by=ctx.get("email") or "unknown")
    _executor_accounts.write_audit(db, "LIVE_ORDERS_DISABLED", "live orders disabled", actor=ctx.get("email"))
    db.commit()
    return JSONResponse({"ok": True})


@app.get("/admin/executor")
async def page_executor_admin(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return RedirectResponse("/login", status_code=303)
    if ctx.get("is_admin"):
        # For the "create account" form's user picker -- account creation
        # itself is admin-only (POST /api/executor/accounts), same as the
        # roster page's own user list (main.py's admin_roster_page()).
        ctx["all_users"] = db.query(UserModel).order_by(UserModel.id).all()
    return _template_or_fallback(request, templates, "executor_admin.html", ctx)

def _csv_response(columns: list, rows: list, filename: str) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([getattr(row, col) for col in columns])
    return Response(content=buf.getvalue(), media_type="text/csv",
                     headers={"Content-Disposition": f"attachment; filename={filename}"})

@app.get("/api/export/metasignals-trades.csv")
async def export_metasignals_trades_csv(request: Request, since: Optional[str] = None, db: Session = Depends(get_db)):
    """Admin-only, matching every other MetaSignals route's convention --
    this is a singleton $500 paper account with no owner concept at all
    (see metasignals_paper_engine.py's own docstring), not an owner-scoped
    route like the three above."""
    from database import MetaSignalsPaperOrder as _MetaSignalsPaperOrder
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    query = db.query(_MetaSignalsPaperOrder)
    if since:
        query = query.filter(_MetaSignalsPaperOrder.closed_at >= since)
    rows = query.order_by(_MetaSignalsPaperOrder.id.asc()).all()
    columns = [c.name for c in _MetaSignalsPaperOrder.__table__.columns]
    return _csv_response(columns, rows, "metasignals_trades_export.csv")

@app.get("/account")
async def account(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    from database import NotificationPreference as _NotificationPreference
    pref = db.query(_NotificationPreference).filter_by(user_id=ctx["user"].id).first()
    ctx["notification_prefs"] = _notification_preference_dict(pref, ctx["user"].id)
    return _template_or_fallback(request, templates, "account.html", ctx)

@app.post("/account/profile")
async def update_profile(request: Request, payload: Dict[str, Any], db: Session = Depends(get_db)):
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    user = db.query(UserModel).filter(UserModel.id == uid).first()
    if user:
        if "username" in payload: user.username = str(payload["username"]).strip()[:50]
        if "tradingview_id" in payload: user.tradingview_id = str(payload["tradingview_id"]).strip()
        if "session_tz" in payload: user.session_tz = str(payload["session_tz"]).strip()
        db.commit()
    return {"status": "ok", "ok": True}

@app.post("/account/password")
async def update_password(request: Request, payload: Dict[str, Any], db: Session = Depends(get_db)):
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    new_pass = payload.get("password")
    if not new_pass: return JSONResponse({"ok": False, "error": "No password"}, status_code=400)
    user = db.query(UserModel).filter(UserModel.id == uid).first()
    if user:
        user.password_hash = auth.hash_password(new_pass)
        db.commit()
    return {"ok": True}

@app.post("/account/settings")
async def account_settings(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    user = db.query(UserModel).filter(UserModel.id == uid).first()
    data = await request.json()
    if user:
        user.operator_flex = bool(data.get("operator_flex", False))
        db.commit()
    return {"status": "ok"}


# Telegram push build (2026-11-xx) -- per-user (not per-account) mobile
# alert preferences. Same uid = request.session.get(auth.SESSION_KEY)
# auth shape as the three /account/* routes directly above -- no
# account_id, no owner-or-admin check needed, since this mutates only the
# logged-in user's own row.
def _notification_preference_dict(pref, user_id: int) -> Dict[str, Any]:
    if pref is None:
        return {"user_id": user_id, "telegram_chat_id": None,
                 "notify_fill": True, "notify_breakeven": True, "notify_exit": True,
                 "notify_email_enabled": True}
    return {
        "user_id": pref.user_id, "telegram_chat_id": pref.telegram_chat_id,
        "notify_fill": pref.notify_fill, "notify_breakeven": pref.notify_breakeven, "notify_exit": pref.notify_exit,
        "notify_email_enabled": pref.notify_email_enabled,
    }


@app.get("/api/account/notification-preferences")
async def get_notification_preferences(request: Request, db: Session = Depends(get_db)):
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    from database import NotificationPreference as _NotificationPreference
    pref = db.query(_NotificationPreference).filter_by(user_id=uid).first()
    return {"ok": True, "preferences": _notification_preference_dict(pref, uid)}


@app.post("/api/account/notification-preferences")
async def update_notification_preferences(request: Request, payload: Dict[str, Any], db: Session = Depends(get_db)):
    """Independent-field, omitted-leaves-unchanged body, same convention
    as CMEConfigRequest/AltMatrixConfigRequest -- lazy-creates the row on
    first write."""
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    from database import NotificationPreference as _NotificationPreference
    pref = db.query(_NotificationPreference).filter_by(user_id=uid).first()
    if pref is None:
        pref = _NotificationPreference(user_id=uid)
        db.add(pref)
        db.flush()
    if "telegram_chat_id" in payload:
        raw = payload["telegram_chat_id"]
        pref.telegram_chat_id = str(raw).strip() or None if raw is not None else None
    if "notify_fill" in payload: pref.notify_fill = bool(payload["notify_fill"])
    if "notify_breakeven" in payload: pref.notify_breakeven = bool(payload["notify_breakeven"])
    if "notify_exit" in payload: pref.notify_exit = bool(payload["notify_exit"])
    if "notify_email_enabled" in payload: pref.notify_email_enabled = bool(payload["notify_email_enabled"])
    db.commit()
    return {"ok": True, "preferences": _notification_preference_dict(pref, uid)}


@app.post("/api/account/telegram-test")
async def telegram_test_alert(request: Request, db: Session = Depends(get_db)):
    """Sends one real test message to the logged-in user's own configured
    chat ID right now -- same "fire a real test now" precedent as the
    existing admin-only /api/admin/test-notify, just per-user instead of
    admin-only, and Telegram instead of email. Falls back to the
    TELEGRAM_CHAT_ID env var for the admin user with no saved chat_id yet,
    same as send_account_telegram()'s own fallback."""
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    from database import NotificationPreference as _NotificationPreference
    pref = db.query(_NotificationPreference).filter_by(user_id=uid).first()
    chat_id = pref.telegram_chat_id if pref is not None else None
    if not chat_id:
        user = db.query(UserModel).filter(UserModel.id == uid).first()
        if user is not None and user.is_admin:
            chat_id = os.getenv("TELEGRAM_CHAT_ID", "") or None
    if not chat_id:
        return JSONResponse({"ok": False, "error": "No Telegram chat ID configured yet -- save one above first."}, status_code=400)
    import notify
    ok = notify._send_telegram_raw(chat_id, "✅ Kabroda test alert — if you can see this, push notifications are working.")
    if not ok:
        return JSONResponse({"ok": False, "error": "Telegram send failed -- check TELEGRAM_BOT_TOKEN is set and the chat ID is correct."}, status_code=502)
    return {"ok": True}


# --- ADMIN ROUTES ---
# /admin/simulator + market_simulator.py archived 2026-08-28 -- Andy's call:
# it was an earlier attempt at what Kabroda AI Brain now does properly, and
# its own logic ("Predator Stop"/"Primal Max"/"Jailbreaks") didn't match the
# real, current methodology anyway (a stale duplicate, same class of problem
# market_radar.py's dead scorer had before this session's Phase 4 rewrite).

# /admin/research removed 2026-08-30 -- see the /suite/research-lab removal
# note above.

# /admin/mission + mission_brief.html removed 2026-08-30 -- a static
# glossary page teaching an older, unrelated framework (MAGNET/SUFFOCATED/
# JAILBREAK templates, hardcoded "2025 DATA" stats) that predates even the
# graded-conviction model, let alone tonight's calibrated-gate rebuild.
# Not linked from anywhere live (grepped every template + main.py) -- only
# reachable by typing the exact URL. Archived, not rewritten: the real
# rules now live in CLAUDE.md and KABRODA_REBUILD_SPEC.md, not a hand-authored
# admin page that would need to be kept in sync by hand every time the
# system changes.

@app.get("/admin")
async def admin_roster_page(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx["is_admin"]: return RedirectResponse("/")
    users = db.query(UserModel).all()
    ctx["users"] = users
    # latest_daily_digest/recent_suggestions (DailyAuditLog/AuditSuggestionLog)
    # removed 2026-09-23 (V2 Crown retirement, Audit-AI surface retirement)
    # -- confirmed dead even before this removal: templates/admin.html never
    # rendered either context key, so this was a wasted query on every page
    # load, not a real dependency.
    # 2026-09-23 -- the admin-manageable email distribution list
    # (notify.py::send_admin_email() reads these same rows directly).
    ctx["email_subscribers"] = db.query(EmailSubscriber).order_by(EmailSubscriber.id.desc()).all()
    return _template_or_fallback(request, templates, "admin.html", ctx)

@app.post("/admin/add-email-subscriber")
async def admin_add_email_subscriber(request: Request, db: Session = Depends(get_db)):
    """2026-09-23 -- adds a real recipient to notify.py's DB-backed
    distribution list, additive to the existing SMTP_DEST env var (see
    that module's own header). No site login required for someone to be
    on this list -- deliberately no FK to UserModel."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"): return JSONResponse({"ok": False, "error": "Unauthorized"})
    payload = await request.json()
    email = (payload.get("email") or "").strip().lower()
    label = (payload.get("label") or "").strip() or None
    if not email or "@" not in email:
        return JSONResponse({"ok": False, "error": "A valid email address is required"})
    existing = db.query(EmailSubscriber).filter(EmailSubscriber.email == email).first()
    if existing:
        if existing.is_active:
            return JSONResponse({"ok": False, "error": "That address is already on the list"})
        # Re-adding a previously-removed address reactivates the same row
        # rather than violating the unique constraint with a duplicate.
        existing.is_active = True
        existing.label = label or existing.label
        existing.added_by = ctx.get("email")
        existing.added_at = datetime.utcnow()
        db.commit()
        return JSONResponse({"ok": True})
    db.add(EmailSubscriber(email=email, label=label, is_active=True, added_by=ctx.get("email")))
    db.commit()
    return JSONResponse({"ok": True})

@app.post("/admin/delete-email-subscriber")
async def admin_delete_email_subscriber(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"): return JSONResponse({"ok": False, "error": "Unauthorized"})
    payload = await request.json()
    sub_id = payload.get("subscriber_id")
    try:
        sub_id_int = int(sub_id) if sub_id is not None else None
    except (TypeError, ValueError):
        # A non-numeric subscriber_id used to raise straight into the
        # catch-all HTML 500 handler -- admin.html's JS does `await
        # res.json()` on the response, which would then throw on the HTML
        # body instead of surfacing this specific message. Caught here
        # 2026-09-23 so a bad id is a clean JSON error like every other
        # validation failure in this route/its sibling add route.
        return JSONResponse({"ok": False, "error": "subscriber_id must be a number"})
    sub = db.query(EmailSubscriber).filter(EmailSubscriber.id == sub_id_int).first() if sub_id_int else None
    if not sub:
        return JSONResponse({"ok": False, "error": "Subscriber not found"})
    db.delete(sub)
    db.commit()
    return JSONResponse({"ok": True})

# /admin/export-audit-ledger removed 2026-09-23 (V2 Crown retirement,
# Andy's ruling: retire the whole Audit-AI dashboard surface entirely,
# not rebuilt against Traveler data) -- it was 100% CampaignLog/
# DailyAuditLog/AuditSuggestionLog/TrialsLog-sourced, all four V2-lineage
# tables. Removed together with its nav.html link, its dashboard button
# (copyAuditExport()), /api/v1/system/audit-suggestions, the Analysis
# tab's "Run Analysis" trigger + 12h background scheduler, and the three
# now-orphaned tables -- see AGENT_LOG.md for the full removal record.

@app.post("/admin/delete-user")
async def admin_delete_user(request: Request, user_id: str = Form(...), db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"): return RedirectResponse("/")
    user_to_delete = db.query(UserModel).filter(UserModel.id == int(user_id)).first()
    if user_to_delete:
        db.delete(user_to_delete)
        db.commit()
    return RedirectResponse(url="/admin", status_code=303)

@app.post("/admin/create-user")
async def admin_create_user(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"): return JSONResponse({"ok": False, "error": "Unauthorized"})
    payload = await request.json()
    email = (payload.get("email") or "").strip().lower()
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    if not email or not username or not password:
        return JSONResponse({"ok": False, "error": "Email, username, and password are all required"})
    if db.query(UserModel).filter(UserModel.email == email).first():
        return JSONResponse({"ok": False, "error": "A user with that email already exists"})
    new_user = UserModel(
        email=email,
        username=username,
        first_name=(payload.get("first_name") or None),
        last_name=(payload.get("last_name") or None),
        password_hash=auth.hash_password(password),
        subscription_status="active",
        tier="basic",
        is_admin=False,
    )
    db.add(new_user)
    db.commit()
    return JSONResponse({"ok": True})

@app.post("/admin/toggle-role")
async def admin_toggle_role(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"): return JSONResponse({"ok": False, "error": "Unauthorized"})
    payload = await request.json()
    target_id = payload.get("user_id")
    user_to_toggle = db.query(UserModel).filter(UserModel.id == int(target_id)).first()
    if user_to_toggle:
        user_to_toggle.is_admin = not user_to_toggle.is_admin
        db.commit()
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "User not found"})

@app.post("/admin/reset-password-manual")
async def admin_reset_password(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"): return JSONResponse({"ok": False, "error": "Unauthorized"})
    payload = await request.json()
    target_id = payload.get("user_id")
    new_password = payload.get("new_password")
    if not new_password: return JSONResponse({"ok": False, "error": "No password provided"})
    user = db.query(UserModel).filter(UserModel.id == int(target_id)).first()
    if user:
        user.password_hash = auth.hash_password(new_password)
        db.commit()
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "User not found"})

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    # 2026-12-05 audit: the full traceback used to be sent to the visitor's
    # browser (code paths, file names, sometimes values). It is now logged
    # server-side only; the visitor sees a plain error page.
    print(f"CRITICAL CRASH on {request.method} {request.url.path}:\n{traceback.format_exc()}")
    return HTMLResponse(
        content="<div style=\"background:#0f172a;color:#ef4444;padding:40px;font-family:monospace;min-height:100vh\">"
                "<h1>Something went wrong</h1><p style=\"color:#cbd5e1\">The error was logged. Please try again.</p></div>",
        status_code=500,
    )
