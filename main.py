# main.py
# ---------------------------------------------------------
# KABRODA UNIFIED SERVER: PRIVATE TEAM TERMINAL
# ---------------------------------------------------------
import os
import json
import traceback
import hmac
import csv
import io
from typing import Any, Dict, Optional, Literal
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Form, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response, FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.templating import Jinja2Templates
from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel

# --- CORE IMPORTS ---
import auth
import battlebox_pipeline
# market_radar module-level import removed 2026-09-24 (V2 Crown
# retirement, Step 3f-i) -- the file itself is deleted (replaced by
# traveler_radar.py, Step 1); main.py's last two call sites
# (/api/radar/snapshot, /api/radar/scan) are removed in the same pass.
import traveler_radar
import gravity_engine
import gravity_math
import kabroda_mas_flow
# ledger_closing_engine/trade_plan_engine/dry_run_split_engine module-level
# imports removed 2026-09-24 (V2 Crown retirement, Step 3e) -- main.py's
# only use of each was creating their lifespan() background task, which
# is gone now (see lifespan()'s own removal comment below). The modules
# themselves are untouched, kept for tests until Step 3f's file deletion.
import traveler_plan_engine
import executor_live_e1_engine
import alt_matrix_engine
import alt_matrix_radar
import core_switch_engine
import cme_engine
import cme_radar
import metasignals_triage
import metasignals_paper_engine
import metasignals_watcher
import metasignals_radar
import account_balance_snapshot
# mtf_confluence_scanner import removed 2026-09-07 (stagnant sweep) -- never
# actually called in this file; the "mtf_confluence_scanner" string at the
# dependency-graph metadata route below is a plain literal, not a reference
# to this module. Real usage lives only in market_radar.py (dossier display,
# not a decision input -- see decision_engine.py's own removal-note comment).
import session_monitor
# agent_core import removed 2026-09-24 -- its only real (non-comment)
# caller in this file, /api/agents/cost, is removed in the same pass.
# The module itself is untouched (still importable, still has real
# functions), just no longer imported here.
import session_manager
import lti_engine

from datetime import datetime, timezone, timedelta

from database import init_db, get_db, UserModel, SessionLock, SessionLocal, MacroNarrativeLog, DecisionJournal, SystemAuditLog, InterpreterLog, LtiCheckpoint, LtiProtocol, SignalPerformanceLog, GravityMemory, EmailSubscriber

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Removed 2026-09-24: "jewel"/"daily_4h1h_audit" (their schedulers were
# archived 2026-08-17, no task has created either since) and "weekly"/
# "ledger_closing"/"trade_plan"/"dry_run_split" (their schedulers were
# deleted outright in the V2 Crown retirement, 2026-09-24) -- all six
# were permanently stuck at their initial PENDING value forever, since
# nothing anywhere in the codebase still wrote to them (confirmed via
# grep before removing each). Left the Active Runners dashboard table
# showing six schedulers that no longer exist, indefinitely "PENDING."
scheduler_health_registry = {
    "session_lock": {"last_run": None, "next_run": None, "status": "PENDING", "error_count": 0, "last_error": None},
    "outcome_tracker": {"last_run": None, "next_run": None, "status": "PENDING", "error_count": 0, "last_error": None},
    "monthly_lti": {"last_run": None, "next_run": None, "status": "DISABLED", "error_count": 0, "last_error": None},
    "gravity_engine": {"last_run": None, "next_run": None, "status": "PENDING", "error_count": 0, "last_error": None},
    "traveler_plan": {"last_run": None, "next_run": None, "status": "PENDING", "error_count": 0, "last_error": None},
    "executor_live_e1": {"last_run": None, "next_run": None, "status": "PENDING", "error_count": 0, "last_error": None},
}


# ==============================================================================
# PHASE 4 — ASYNCIO SCHEDULERS
# No extra dependencies. Each loop calculates sleep duration to next fire time,
# catches all exceptions internally so a crashing agent never kills the server.
# ==============================================================================

# _JEWEL_SCHEDULE removed 2026-08-30 -- see the run_jewel_scheduler()
# removal note below.


def _seconds_until_utc(hour: int, minute: int = 0) -> float:
    """Seconds from now until the next occurrence of hour:minute UTC."""
    now = datetime.now(timezone.utc)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _seconds_until_month_start() -> float:
    """Seconds from now until the first of next calendar month, 00:00 UTC.
    Anchored to the calendar-month boundary (not a rolling 30-day delta) so
    month-length variation (28-31 days) doesn't drift the cadence."""
    now = datetime.now(timezone.utc)
    if now.month == 12:
        target = now.replace(year=now.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        target = now.replace(month=now.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    return (target - now).total_seconds()


def _seconds_until_lock_end() -> float:
    """Seconds until the next NY Futures session lock_end (8:30 AM ET + 30min = 9:00 AM ET).

    Uses session_manager's own DST-aware logic so the target shifts correctly between
    EST (lock_end = 14:00 UTC) and EDT (lock_end = 13:00 UTC) without any hardcoded
    UTC hours. If today's lock_end has already passed, targets tomorrow's lock_end.
    """
    now = datetime.now(timezone.utc)
    session = session_manager.resolve_current_session(now, mode="AUTO")
    lock_end_ts = int(session["anchor_time"]) + 1800
    lock_end_utc = datetime.fromtimestamp(lock_end_ts, tz=timezone.utc)
    if lock_end_utc <= now:
        lock_end_utc += timedelta(days=1)
    return (lock_end_utc - now).total_seconds()


async def _fetch_btc_price() -> float:
    """Fetch current BTC price from the last 15M candle close."""
    try:
        candles = await battlebox_pipeline.fetch_live_15m("BTCUSDT", limit=2)
        return float(candles[-1]["close"]) if candles else 0.0
    except Exception as e:
        print(f"[SCHEDULER] BTC price fetch failed: {e}")
        return 0.0


async def _fire_session_lock_pipeline(date_key: str) -> None:
    """
    Fires the session-lock pipeline (kabroda_mas_flow.run_mas_analysis(),
    which computes the day's levels and writes TravelerPlan) for the given
    date_key if not already run.

    Renamed 2026-09-26 from _fire_senior_analyst() -- "Senior Analyst" was
    the name of the LLM agent this used to trigger, retired 2026-08-17.
    This function has been LLM-free ever since; the old name was a pure
    holdover that never got updated when the agent underneath it was
    replaced by the coded pipeline, and it caused real confusion during
    the 2026-09-26 incident (a human reading "Senior Analyst" in logs/
    scheduler names reasonably assumed it was leftover AI-agent code that
    should have been deleted in the V2 retirement, when it's actually the
    scheduler that fires the CURRENT live pipeline for both v2-era and
    Traveler systems). No behavior changed in this rename -- see the
    2026-09-26 fix below in the same function for the actual bug.

    Two scenarios handled:
    - New lock: get_live_battlebox() creates the lock and fires run_mas_analysis()
      internally via asyncio.create_task(). We detect this via lock_existed_before
      and do NOT fire a second time.
    - Restart recovery: lock already exists but the pipeline was never triggered.
      We read the locked packet directly and call run_mas_analysis() ourselves.
    """
    db = SessionLocal()
    try:
        # Dedup source switched 2026-08-28 (MacroNarrativeLog -> CampaignLog),
        # then again 2026-09-24 (V2 Crown retirement): CampaignLog.is_canonical
        # is only ever set by decision_engine.py's own V2 write path, which is
        # being retired -- SessionLock.mas_completed_at is the real, canonical
        # "did this already run" signal now. Deliberately NOT a bare
        # SessionLock-existence check -- SessionLock is created BEFORE
        # run_mas_analysis() even runs (battlebox_pipeline.py), so existence
        # alone can't distinguish "locked" from "analysis pipeline finished"
        # (see SessionLock.mas_completed_at's own comment for the full
        # reasoning this replaces).
        #
        # REAL PRODUCTION INCIDENT (2026-09-26): this query (and the
        # matching one in run_session_lock_scheduler()'s boot check below)
        # crashed with psycopg.errors.UndefinedColumn every time it ran,
        # because the mas_completed_at column's own migration used an
        # invalid PostgreSQL type name and never actually created the
        # column in production (see database.py's own fix comment). This
        # try/except now catches that class of failure explicitly instead
        # of letting an unrelated DB error silently kill the entire daily
        # pipeline -- see the same defensive fix applied to the boot-time
        # check below.
        existing_brief = db.query(SessionLock).filter(
            SessionLock.symbol == "BTC/USDT",
            SessionLock.date_key == date_key,
            SessionLock.mas_completed_at.isnot(None),
        ).first()
        if existing_brief:
            print(f"[SCHEDULER] Session-lock pipeline already ran for {date_key} — skipping")
            return

        lock_before = db.query(SessionLock).filter(
            SessionLock.symbol == "BTC/USDT",
            SessionLock.date_key == date_key,
        ).first()
        lock_existed_before = lock_before is not None
    except Exception as e:
        print(f"[SCHEDULER] Dedup check query failed (non-fatal, assuming not-yet-run): {e}")
        lock_existed_before = False
    finally:
        db.close()

    print(f"[SCHEDULER] Fetching battlebox for session-lock pipeline ({date_key})...")
    try:
        out = await battlebox_pipeline.get_live_battlebox("BTCUSDT", session_mode="AUTO")
    except Exception as e:
        print(f"[SCHEDULER] Battlebox fetch failed: {e}")
        return

    # 2026-09-28 real production incident (root cause verified from source,
    # not just recalled from the report): "Insufficient calibration data"
    # (out["status"]=="ERROR", battlebox_pipeline.py::_compute_sse_packet()
    # -- fewer than 6 confirmed 5m bars in the 30-minute calibration
    # window) is a TRANSIENT race, not a permanent failure -- the 6th bar
    # (covering the final 5 minutes before lock_end) closes EXACTLY at
    # lock_end, and the exchange can take a moment to publish it. This
    # scheduler fires at lock_end sharp, so it can legitimately race the
    # exchange's own publish latency -- confirmed live on 2026-09-28: the
    # bar existed on a re-fetch ~84 minutes later, but was absent at the
    # exact fire instant. Before this fix, this hit the SAME "give up
    # entirely, no retry" branch below as a genuinely fatal error (a real
    # API outage, "No Data") -- that silent give-up, with zero retry and
    # zero alert, is why the entire day was a total loss (no lock, no
    # email, no traveler plan, stable across every check that day).
    # Treated the same way the ALREADY-WORKING "CALIBRATING" case is: wait,
    # then retry once. This is a scheduling-resilience fix for a feed-
    # latency race, NOT a design change to the calibration gate itself --
    # it still requires all 6 bars on every attempt, never silently
    # accepts 5 (which would quietly narrow the r30 range/24h value area
    # on the feed the whole session SSOT depends on).
    needs_retry = out.get("status") == "CALIBRATING" or (
        out.get("status") == "ERROR" and "Insufficient calibration data" in (out.get("message") or "")
    )
    if needs_retry:
        reason = out.get("message") or "Session CALIBRATING"
        print(f"[SCHEDULER] {reason} — waiting 2 min and retrying (lock_end / 9:00 AM ET)...")
        await asyncio.sleep(120)
        try:
            out = await battlebox_pipeline.get_live_battlebox("BTCUSDT", session_mode="AUTO")
        except Exception as e:
            print(f"[SCHEDULER] Battlebox retry failed: {e}")
            return

    if out.get("status") == "ERROR":
        error_msg = out.get("message")
        print(f"[SCHEDULER] Battlebox error: {error_msg}")
        # 2026-09-28: a give-up here (initial fatal error, or the one
        # retry above also failing) used to be completely silent --
        # exactly what let the whole day pass with no lock, no email, and
        # no alert until Andy noticed the radar himself hours later. Loud
        # failure now, matching this codebase's own established
        # discipline elsewhere (executor alerts, "CHECK THE EXCHANGE
        # DIRECTLY" emails) -- never silent on a total pipeline failure.
        try:
            import notify
            notify.send_admin_email(
                f"KABRODA ALERT -- session-lock pipeline failed for {date_key}",
                f"The session-lock pipeline could not produce today's levels: {error_msg}\n\n"
                f"This means no BO/BD triggers, no TravelerPlan, and no lock email for {date_key} "
                f"unless this resolves on its own before the next scheduled attempt. "
                f"CHECK THE SITE/EXCHANGE FEED DIRECTLY.",
            )
        except Exception as e:
            print(f"[SCHEDULER] Failure-alert email itself failed: {e}")
        return

    if not lock_existed_before:
        # New lock was created — get_live_battlebox() already fired run_mas_analysis()
        # internally via asyncio.create_task(). No double-fire.
        print(f"[SCHEDULER] New session lock created — session-lock pipeline fired via battlebox")
        return

    # Restart recovery: existing lock, pipeline not triggered — fire directly
    session_info = out.get("battlebox", {}).get("session", {})
    session_id = session_info.get("id")
    if not session_id:
        print("[SCHEDULER] Could not extract session_id from battlebox response — aborting")
        return

    db = SessionLocal()
    try:
        lock_record = db.query(SessionLock).filter(
            SessionLock.symbol == "BTC/USDT",
            SessionLock.session_id == session_id,
            SessionLock.date_key == date_key,
        ).first()
        if not lock_record:
            print(f"[SCHEDULER] No session lock found for {date_key} — aborting")
            return
        pkt = json.loads(lock_record.packet_data)
    finally:
        db.close()

    print(f"[SCHEDULER] Firing session-lock pipeline directly (restart recovery) for {date_key} lock_end (9:00 AM ET)...")
    try:
        await asyncio.to_thread(
            kabroda_mas_flow.run_mas_analysis,
            symbol="BTC/USDT",
            session_id=session_id,
            date_key=date_key,
            battlebox_payload=pkt,
        )
    except Exception as e:
        print(f"[SCHEDULER] Session-lock pipeline direct fire failed: {e}")


_WATCHDOG_POLL_SECONDS = 30
_WATCHDOG_MAX_CHECKS = 10   # ~270s of polling (9 waits x 30s) before giving up -- see the
# 2026-09-29 correction note below: the first real observed run_mas_analysis()
# completion took 156s (13:00:01 fire -> 13:02:37.19 mas_completed_at,
# DeepSeek's prod-DB read, Kabroda AI Brain AGENT_LOG.md 2026-09-29 08:26 CT)
# -- comfortably UNDER this budget with real margin, unlike this constant's
# first value (100s), which this same real number would have already
# exceeded had it landed a few seconds later.


async def _alert_if_lock_pipeline_did_not_complete(date_key: str) -> None:
    """2026-09-28 (Andy's own request, after two consecutive real
    incidents where a day's session silently never locked): a backstop,
    independent of WHY the pipeline might fail. Every fix so far --
    2026-09-26's mas_completed_at migration bug, 2026-09-28's calibration-
    race -- has been reactive, closing one specific failure mode after it
    already cost a day. This checks the actual OUTCOME (did
    mas_completed_at get set for today) rather than any specific step,
    so a genuinely different, not-yet-discovered failure mode still gets
    caught and alerted on, instead of silently costing another day the
    way the first two did. Called after every fire attempt (boot-time
    recovery and the normal scheduled fire alike) -- deliberately NOT
    inside _fire_session_lock_pipeline() itself, so a bug in THAT
    function's own control flow (an early return, an unhandled path)
    can't also silently skip this check the way it skipped the pipeline
    itself. Never raises -- a bug in this watchdog must never affect the
    scheduler it's watching.

    2026-09-29 correction (Andy's own live observation, the first day
    this watchdog ran end-to-end against the ordinary happy path):
    _fire_session_lock_pipeline()'s "new lock" branch above fires
    run_mas_analysis() via asyncio.create_task() -- fire-and-forget, not
    awaited -- specifically so callers of get_live_battlebox() elsewhere
    (e.g. a radar page load) never block on a full analysis run. That
    means on the NORMAL every-day path (no prior lock for today, which is
    every day), _fire_session_lock_pipeline() returns the instant the
    SessionLock row is created, well before the background task actually
    finishes fetching candles across 5 timeframes and writing
    mas_completed_at. A single immediate check here was firing a false
    "did not complete" alert on ordinary days, not just genuine failures
    -- exactly what Andy saw 2026-09-29 at the 13:00 UTC / 8:00 AM CT
    scheduled fire: a first "couldn't find anything" alert, followed
    shortly after by the real, correct lock email once run_mas_analysis()
    actually finished. (The restart-recovery branch is unaffected by this
    -- it awaits run_mas_analysis() directly via asyncio.to_thread, so
    it's already fully resolved by the time this function is even
    called; polling below is a harmless no-op there, since the very
    first check already finds it done.)

    Fix: poll with a real, bounded wait instead of one immediate check --
    check now; if not complete, wait and recheck, up to
    _WATCHDOG_MAX_CHECKS times, before alerting. This is not a redesign
    of the backstop's own purpose (still fires on ANY failure mode, known
    or not) -- it just gives the ordinary fire-and-forget completion path
    a real chance to finish first."""
    for attempt in range(_WATCHDOG_MAX_CHECKS):
        try:
            db = SessionLocal()
            try:
                completed = db.query(SessionLock).filter(
                    SessionLock.symbol == "BTC/USDT",
                    SessionLock.date_key == date_key,
                    SessionLock.mas_completed_at.isnot(None),
                ).first()
            finally:
                db.close()
        except Exception as e:
            print(f"[SCHEDULER] Watchdog check itself failed (non-fatal): {e}")
            return
        if completed is not None:
            return
        if attempt < _WATCHDOG_MAX_CHECKS - 1:
            await asyncio.sleep(_WATCHDOG_POLL_SECONDS)

    print(f"[SCHEDULER] WATCHDOG: session-lock pipeline did NOT complete for {date_key} -- alerting")
    try:
        import notify
        notify.send_admin_email(
            f"KABRODA ALERT -- no completed session lock for {date_key}",
            f"The session-lock pipeline was attempted for {date_key} but SessionLock."
            f"mas_completed_at is still not set after polling for it -- there may be no "
            f"BO/BD triggers, no TravelerPlan, and no lock email for today. CHECK THE "
            f"SITE/EXCHANGE FEED DIRECTLY. This is an independent backstop check, not tied "
            f"to any specific known failure mode -- it fires whenever the pipeline's own "
            f"attempt (including its own retry) did not reach completion, for any reason.",
        )
    except Exception as e:
        print(f"[SCHEDULER] Failure-alert email itself failed: {e}")


async def run_session_lock_scheduler() -> None:
    """
    Daily at 14:00 UTC (9:00 AM ET). Calls _fire_session_lock_pipeline()
    which handles both the normal-operation and restart-recovery paths
    without double-firing.

    Renamed 2026-09-26 from run_senior_analyst_scheduler() -- see
    _fire_session_lock_pipeline()'s own docstring for why.

    Boot-time logic:
    - If it is past 14:00 UTC and no brief exists for today: fire immediately.
    - If it is before 14:00 UTC: wait for the scheduled time.
    """
    print("[SCHEDULER] Session-lock scheduler starting...")

    now = datetime.now(timezone.utc)
    _boot_session = session_manager.resolve_current_session(now, mode="AUTO")
    _boot_lock_end_ts = int(_boot_session["anchor_time"]) + 1800
    if now.timestamp() >= _boot_lock_end_ts:
        date_key = _boot_session["date_key"]
        print(f"[SCHEDULER] Boot check: looking for today's session-lock pipeline result ({date_key})...")
        # REAL PRODUCTION INCIDENT (2026-09-26): this boot-time check used
        # to have no except clause of its own -- only the outer while-loop
        # below had one, and this code runs BEFORE that loop. When the
        # mas_completed_at column migration silently failed in production
        # (see database.py's own fix comment), this exact query crashed
        # with an uncaught psycopg.errors.UndefinedColumn, which killed
        # this entire coroutine (and therefore app.state.session_lock_task)
        # before it ever reached the loop -- no scheduled fire ever
        # happened again until the next full app restart. Wrapped in its
        # own try/except now so a DB hiccup here degrades to "assume not
        # yet run, try anyway" instead of silently killing the whole daily
        # pipeline for the rest of the process's life.
        existing = None
        db = SessionLocal()
        try:
            # Dedup source switched 2026-08-28, then 2026-09-24 -- see
            # _fire_session_lock_pipeline()'s matching comment above for
            # the full reasoning (SessionLock.mas_completed_at, not a bare
            # existence check, not CampaignLog.is_canonical -- that
            # table's only writer is being retired).
            existing = db.query(SessionLock).filter(
                SessionLock.symbol == "BTC/USDT",
                SessionLock.date_key == date_key,
                SessionLock.mas_completed_at.isnot(None),
            ).first()
        except Exception as e:
            print(f"[SCHEDULER] Boot-time dedup check failed (non-fatal, firing anyway): {e}")
        finally:
            db.close()

        if existing:
            print(f"[SCHEDULER] Boot: session-lock pipeline already ran today ({date_key}) — skipping")
        else:
            print(f"[SCHEDULER] Boot: no result for today and past lock_end (9:00 AM ET) — firing now...")
            try:
                await _fire_session_lock_pipeline(date_key)
            except Exception as e:
                print(f"[SCHEDULER] Boot-time session-lock pipeline failed: {e}")
            await _alert_if_lock_pipeline_did_not_complete(date_key)

    while True:
        try:
            seconds = _seconds_until_lock_end()
            next_run_dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            scheduler_health_registry["session_lock"]["next_run"] = next_run_dt.isoformat()
            scheduler_health_registry["session_lock"]["status"] = "WAITING"

            print(f"[SCHEDULER] Session-lock pipeline: next fire in {seconds / 3600:.1f}h (lock_end / 9:00 AM ET)")
            await asyncio.sleep(seconds)

            scheduler_health_registry["session_lock"]["status"] = "EXECUTING"

            _fire_now = datetime.now(timezone.utc)
            _fire_session = session_manager.resolve_current_session(_fire_now, mode="AUTO")
            date_key = _fire_session["date_key"]
            print(f"[SCHEDULER] Session-lock pipeline scheduled fire — {date_key} lock_end (9:00 AM ET)")
            await _fire_session_lock_pipeline(date_key)
            await _alert_if_lock_pipeline_did_not_complete(date_key)

            scheduler_health_registry["session_lock"]["last_run"] = datetime.now(timezone.utc).isoformat()
            scheduler_health_registry["session_lock"]["status"] = "WAITING"
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[SCHEDULER] Session-lock scheduler error: {e}")
            scheduler_health_registry["session_lock"]["error_count"] += 1
            scheduler_health_registry["session_lock"]["last_error"] = str(e)
            scheduler_health_registry["session_lock"]["status"] = "ERROR"
            await asyncio.sleep(300)


# run_jewel_scheduler() removed 2026-08-30 -- drove jewel_specialist.py's 6x/
# daily snapshot of the old confluence vote-tally/JEWEL signal, both gone
# (see mtf_confluence_scanner.py's removal note). jewel_specialist.py
# archived, its only purpose was feeding this scheduler.


# run_weekly_scheduler() removed 2026-09-24 -- it had been a complete
# no-op since 2026-08-17: both things it fired (the Elliott Wave
# Specialist LLM interpreter and the Performance Auditor/Audit-AI H1-H6
# suite) were disabled/archived that day, leaving a background task that
# woke up every Sunday 23:00 UTC, updated its own status to EXECUTING,
# ran zero real code, set status back to WAITING, and slept another week
# -- confirmed via direct read of the function body before removing it,
# not assumed. `_seconds_until_sunday_2300()` (its only caller) removed
# with it. `scheduler_health_registry["weekly"]` entry removed below.
# kabroda_macro_engine.py's own deterministic ZigZag wave-pivot detection
# is unaffected -- always a separate 24h subprocess, never driven by this.


# run_daily_4h1h_audit_scheduler (audit_ai.py, H7-H16) archived 2026-08-17 --
# Kabroda Audit AUDIT_FINDINGS.md confirmed record-only, never fed a live
# decision. Module moved to _archive/. See REBUILD_PLAN.md.


async def run_monthly_lti_scheduler() -> None:
    """
    First of every calendar month, 00:00 UTC: run the KULTI monthly confluence
    audit (lti_engine.run_lti_audit, deterministic, no LLM) and write one
    LtiCheckpoint row. Advisory-only -- never auto-executes anything.

    2026-08-30: the AI interpreter step (lti_interpreter.run_lti_interpretation)
    is removed -- Andy's call, no LLM tied to Kabroda's cost path, and no
    generated publication/brief of any kind. The deterministic audit itself
    stays; it's real numeric data (BBWP/PMARP/RSI/etc.), not a written brief.
    """
    print("[SCHEDULER] Monthly LTI scheduler starting (KULTI confluence audit)...")
    while True:
        try:
            seconds = _seconds_until_month_start()
            next_run_dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            scheduler_health_registry["monthly_lti"]["next_run"] = next_run_dt.isoformat()
            scheduler_health_registry["monthly_lti"]["status"] = "WAITING"

            print(f"[SCHEDULER] Monthly LTI: next run in {seconds / 3600:.1f}h (1st of month, 00:00 UTC)")
            await asyncio.sleep(seconds)

            scheduler_health_registry["monthly_lti"]["status"] = "EXECUTING"

            now = datetime.now(timezone.utc)
            date_key = now.strftime("%Y-%m")
            first_of_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)

            _db = SessionLocal()
            try:
                _already_ran = _db.query(LtiCheckpoint).filter(
                    LtiCheckpoint.symbol == "BTC/USDT",
                    LtiCheckpoint.created_at >= first_of_month,
                ).first()
            finally:
                _db.close()

            if _already_ran:
                print(f"[SCHEDULER] Monthly LTI audit already ran this month ({_already_ran.date_key}) — skipping")
            else:
                print(f"[SCHEDULER] Monthly LTI audit firing for {date_key} (1st of month, 00:00 UTC)...")
                try:
                    audit = await asyncio.to_thread(lti_engine.run_lti_audit, symbol="BTC/USDT")

                    _db2 = SessionLocal()
                    try:
                        _db2.add(LtiCheckpoint(symbol=audit["symbol"], date_key=date_key,
                            bbwp=audit["bbwp"], bbwp_state=audit["bbwp_state"],
                            pmarp=audit["pmarp"], pmarp_state=audit["pmarp_state"],
                            rsi_weekly=audit["rsi_weekly"], pct_below_high=audit["pct_below_high"],
                            krown_cross_state=audit["krown_cross_state"], weekly_ema_trend=audit["weekly_ema_trend"],
                            low_month_day_flag=audit["low_month_day_flag"], moon_phase_flag=audit["moon_phase_flag"],
                            moon_phase_label=audit["moon_phase_label"], hash_ribbons_state=audit["hash_ribbons_state"],
                            fear_greed_value=audit["fear_greed_value"], fear_greed_label=audit["fear_greed_label"],
                            accumulation_signals_firing=audit["accumulation_signals_firing"],
                            distribution_signals_firing=audit["distribution_signals_firing"],
                            conviction_label=audit["conviction_label"], wave_label_snapshot=audit["wave_label_snapshot"],
                            gravity_cross_confirm=audit["gravity_cross_confirm"], nearest_macro_level=audit["nearest_macro_level"],
                        ))
                        _db2.commit()
                    finally:
                        _db2.close()
                    print(f"[SCHEDULER] Monthly LTI audit: conviction={audit['conviction_label']}")
                except Exception as e:
                    print(f"[SCHEDULER] Monthly LTI audit failed: {e}")

            scheduler_health_registry["monthly_lti"]["last_run"] = datetime.now(timezone.utc).isoformat()
            scheduler_health_registry["monthly_lti"]["status"] = "WAITING"

            # Sleep 1h to clear the month-start window before recalculating next fire
            await asyncio.sleep(3600)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[SCHEDULER] Monthly LTI outer error: {e}")
            scheduler_health_registry["monthly_lti"]["error_count"] += 1
            scheduler_health_registry["monthly_lti"]["last_error"] = str(e)
            scheduler_health_registry["monthly_lti"]["status"] = "ERROR"
            await asyncio.sleep(300)


# ==============================================================================
# OUTCOME TRACKER — runs every 4 hours
# Fills DecisionJournal outcome fields for rows older than 4h.
# ==============================================================================

def _do_outcome_tick(current_price: float) -> None:
    """Core outcome-tracker logic. Extracted for testability.

    2026-09-26 (independent audit finding, V2 Crown retirement follow-up):
    this used to also fill CampaignLog.target_hit for closed rows. Removed --
    CampaignLog's only writer (decision_engine.py's V2 gate, plus the
    is_canonical-setting upsert in the now-deleted _inject_brief_to_
    database()) was deleted 2026-09-24, so no CampaignLog row has been
    created or had is_canonical set since. This block was a permanently-
    empty no-op query running every 4 hours against a table nothing writes
    to anymore -- not harmful, but exactly the "still touching V2" pattern
    this repo is being audited to remove.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - timedelta(hours=4)
    db = SessionLocal()
    try:
        pending = db.query(DecisionJournal).filter(
            DecisionJournal.outcome_direction_correct.is_(None),
            DecisionJournal.timestamp < cutoff,
        ).all()

        filled = 0
        for row in pending:
            if not row.asset_price or row.asset_price == 0:
                continue
            pct_move = (current_price - row.asset_price) / row.asset_price * 100
            bias = row.confluence_direction
            if bias == "LONG":
                correct = pct_move > 0
            elif bias == "SHORT":
                correct = pct_move < 0
            else:
                correct = False
            row.outcome_price_4h = current_price
            row.outcome_pct_move_4h = round(pct_move, 4)
            row.outcome_direction_correct = correct
            filled += 1

        db.commit()
        print(f"[OUTCOME TRACKER] Filled {filled} DJ rows")
    except Exception as e:
        print(f"[OUTCOME TRACKER] DB error: {e}")
        db.rollback()
    finally:
        db.close()


async def run_outcome_tracker() -> None:
    """Every 4 hours: fills 4H outcome fields on DecisionJournal.
    Runs immediately on boot to backfill any existing unprocessed rows."""
    print("[SCHEDULER] Outcome Tracker starting...")
    while True:
        try:
            scheduler_health_registry["outcome_tracker"]["status"] = "EXECUTING"

            current_price = await _fetch_btc_price()
            if current_price > 0:
                _do_outcome_tick(current_price)
            else:
                print("[OUTCOME TRACKER] Could not fetch BTC price — skipping tick")

            scheduler_health_registry["outcome_tracker"]["last_run"] = datetime.now(timezone.utc).isoformat()

            seconds = 14400
            next_run_dt = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            scheduler_health_registry["outcome_tracker"]["next_run"] = next_run_dt.isoformat()
            scheduler_health_registry["outcome_tracker"]["status"] = "WAITING"

            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[OUTCOME TRACKER] Outer error: {e}")
            scheduler_health_registry["outcome_tracker"]["error_count"] += 1
            scheduler_health_registry["outcome_tracker"]["last_error"] = str(e)
            scheduler_health_registry["outcome_tracker"]["status"] = "ERROR"
            await asyncio.sleep(300)


# _run_analysis_loop_body()/run_analysis_loop_scheduler() removed 2026-09-23
# (V2 Crown retirement, Audit-AI surface retirement, Andy's explicit
# "retire entirely" ruling) -- this was the 12h background scheduler behind
# the dashboard's "Run Analysis" button, writing 30-day CampaignLog win-
# rate/PnL stats into AuditSuggestionLog (both now gone). Its lifespan()
# task wiring is removed in the same commit -- see lifespan()'s own
# removal comment below.


@asynccontextmanager
async def lifespan(app: FastAPI):
    print(">>> BOOTING KABRODA SYSTEM: Initializing Database Schema...")
    init_db()
    try:
        import executor_crypto
        executor_crypto.validate_key_configured()
    except Exception as e:
        # Deliberately NOT a hard crash of the whole app -- EXECUTOR_
        # CREDENTIAL_KEY won't exist on Render until Andy actually sets
        # it, and this is a Stage-1-only feature nobody is using yet;
        # crashing all of kabroda.com over an unconfigured, not-yet-active
        # subsystem would be a far worse outcome than a loud boot warning.
        # The credential-set/decrypt routes themselves still fail cleanly
        # if actually used before the key is configured.
        print(f">>> WARNING: executor credential encryption is not configured -- {e}")
    app.state.gravity_task          = asyncio.create_task(gravity_engine.run_gravity_ingestion_loop())
    # ledger_task/trade_plan_task/dry_run_split_task/executor_live_task
    # (ledger_closing_engine/trade_plan_engine/dry_run_split_engine/
    # executor_live_engine's own loops) removed from boot 2026-09-24 (V2
    # Crown retirement, Step 3e) -- Phase A already confirmed no
    # ExecutorAccount is left on GATE_V2/MGMT_SPLIT, so none of these
    # loops has any live account left to act on. The underlying modules/
    # functions are NOT deleted yet (Step 3f) -- tests still call them
    # directly (e.g. tests/test_dry_run_split_engine.py calls
    # executor_engine.process_fill() directly), so only the boot-time
    # task creation stops here, not the code itself.
    app.state.traveler_plan_task    = asyncio.create_task(traveler_plan_engine.run_traveler_plan_loop())
    app.state.executor_live_e1_task = asyncio.create_task(executor_live_e1_engine.run_executor_live_e1_loop())
    app.state.session_lock_task     = asyncio.create_task(run_session_lock_scheduler())
    # Alt Matrix (SOL/ETH 4H swing, 2026-10-10) -- fully isolated from the
    # two loops above (BTC Iron Wall, see alt_matrix_engine.py's own
    # header). Safe to boot now with zero AltMatrixConfig rows configured
    # yet: both loops simply find nothing enabled and do nothing each
    # tick. DRY_RUN only until Andy's Step 6 live-API checks are done --
    # no AltMatrixConfig row has been created for any account, so neither
    # loop can place a real order regardless.
    app.state.alt_matrix_signal_task = asyncio.create_task(alt_matrix_engine.run_alt_matrix_signal_loop())
    app.state.alt_matrix_watch_task  = asyncio.create_task(alt_matrix_engine.run_alt_matrix_watch_loop())
    # Core Switch (2026-12-05, the long-term BTC track; Brain repo
    # ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md) -- one daily loop, fully isolated.
    # Acts only on accounts with an enabled CoreSwitchConfig row AND
    # market_type == "CORE_SWITCH"; with none configured it does nothing.
    app.state.core_switch_task = asyncio.create_task(core_switch_engine.run_core_switch_loop())
    # MetaSignals Realistic Paper Trading Desk (2026-10-13) -- a THIRD,
    # fully isolated subsystem (BTC Iron Wall / Alt Matrix Iron Wall both
    # apply, see metasignals_triage.py's own header). Only one loop: new
    # plans/orders are created synchronously inline by POST /api/
    # metasignals/alert, not by a polling tick -- this loop only advances
    # paper positions that already exist. Zero real capital at risk no
    # matter what this loop does; it never touches an ExecutorAccount.
    app.state.metasignals_watch_task = asyncio.create_task(metasignals_watcher.run_metasignals_watch_loop())
    # CME Micro Futures via Tradovate (2026-11-04) -- a FOURTH, fully
    # isolated subsystem (see cme_engine.py's own header for the Iron Wall
    # and the deliberate session/watch-loop split, different from Alt
    # Matrix's own). Safe to boot now with zero CMEConfig rows configured:
    # both loops simply find nothing enabled and do nothing each tick.
    # cme_market.py's fetch functions raise NotImplementedError until
    # Tradovate's real Market Data API is confirmed live -- the watch loop
    # catches that per-tick and keeps running harmlessly until that gap is
    # closed (see that module's own header).
    app.state.cme_session_task = asyncio.create_task(cme_engine.run_cme_session_loop())
    app.state.cme_watch_task   = asyncio.create_task(cme_engine.run_cme_watch_loop())
    # Desk-page balance/P&L reporting build (2026-11-xx) -- a FIFTH loop,
    # but deliberately not account-isolated the way the four subsystem
    # loops above are: it reads every active ExecutorAccount regardless of
    # subsystem (Traveler/Alt Matrix/CME alike) and writes ONLY to the new
    # ExecutorAccountBalanceSnapshot table, never to any subsystem's own
    # Plan/Order/Transition tables -- see account_balance_snapshot.py's own
    # header for why this can't be piggybacked onto any existing watch loop.
    app.state.balance_snapshot_task = asyncio.create_task(account_balance_snapshot.run_balance_snapshot_loop())
    # jewel_task (run_jewel_scheduler) removed 2026-08-30 -- see that
    # function's old location for the removal note.
    # weekly_task (run_weekly_scheduler) removed 2026-09-24 -- see that
    # function's own removal note (it had been a confirmed no-op since
    # 2026-08-17).
    # KULTI LTI scheduler pulled 2026-07-08 -- see WORK_LOG.md. The design mixed
    # trading-system paradigms (confluence-count tiers, borrowed JEWEL vocabulary,
    # N-based validation thinking) into what should be a from-first-principles
    # long-term investing system. Off until it's rebuilt properly. Function body
    # left in place below, not deleted, in case pieces (real indicator math,
    # Hash Ribbons) are worth reusing in the rebuild.
    # app.state.lti_task            = asyncio.create_task(run_monthly_lti_scheduler())
    app.state.outcome_tracker_task  = asyncio.create_task(run_outcome_tracker())
    # analysis_loop_task removed 2026-09-23 (V2 Crown retirement, Audit-AI
    # surface retirement) -- see run_analysis_loop_scheduler()'s own former
    # definition site removal comment above.
    app.state.monitor_task          = asyncio.create_task(session_monitor.run_session_monitor_loop())
    # signal_accuracy/signal_flagging/accuracy_report schedulers archived
    # 2026-08-17 per Kabroda Audit REBUILD_PLAN.md -- confirmed record-only,
    # never fed a live decision. Modules moved to _archive/.
    yield
    print(">>> SHUTTING DOWN KABRODA SYSTEM...")
    app.state.gravity_task.cancel()
    app.state.traveler_plan_task.cancel()
    app.state.executor_live_e1_task.cancel()
    app.state.session_lock_task.cancel()
    app.state.alt_matrix_signal_task.cancel()
    app.state.alt_matrix_watch_task.cancel()
    app.state.core_switch_task.cancel()
    app.state.metasignals_watch_task.cancel()
    app.state.cme_session_task.cancel()
    app.state.cme_watch_task.cancel()
    app.state.balance_snapshot_task.cancel()
    app.state.outcome_tracker_task.cancel()
    app.state.monitor_task.cancel()


# signal_accuracy_tracker / signal_flagging_engine / accuracy_report_generator
# scheduler loops archived 2026-08-17 -- Kabroda Audit AUDIT_FINDINGS.md
# confirmed these three (plus signal_weight_manager, see the API routes
# below) never fed any live decision path; genuinely record-only, read
# only by an admin-only dashboard. See REBUILD_PLAN.md. Modules moved to
# _archive/.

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

# --- PUBLIC ROUTES (LOCKED DOWN) ---
@app.get("/")
async def home(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if ctx["is_logged_in"]:
        # 2026-11-11 (page audit, Andy's call): Market Radar duplicates
        # Traveler Desk's own session card (same /api/radar/traveler-
        # snapshot endpoint, same fields) and is no longer the real
        # multi-subsystem view -- /suite/dashboard is. Radar's one unique
        # feature (copy-to-clipboard) was ported to Traveler Desk; the
        # /suite/radar route itself is left live and public (Andy's
        # explicit 2026-08-27 instruction, "let anyone go to the radar and
        # use it") -- only the logged-in landing target changed.
        return RedirectResponse(url="/suite/dashboard", status_code=303)
    return RedirectResponse(url="/login", status_code=303)


# --- HEALTH ENDPOINT ---
@app.get("/health")
async def health():
    """Render health check — no auth required. Returns trimmed scheduler statuses only."""
    trimmed = {
        name: {"last_run": info["last_run"], "status": info["status"]}
        for name, info in scheduler_health_registry.items()
    }
    return {
        "status": "OK",
        "schedulers": trimmed,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# --- SUITE ROUTES ---
@app.get("/suite")
async def suite(request: Request, db: Session = Depends(get_db)):
    # Session Control / "BattleBox" retired 2026-11-11 (page audit, Andy's
    # call: "What is DMR BattleBox, I don't think it's even used?" -- he
    # was right). Its only action called battlebox_pipeline.get_session_
    # review(), deleted in a 2026-05-03 refactor (commit 755df1d) and never
    # updated here -- every click has 500'd for 6 months. The whole manual
    # copy-paste-into-an-external-ChatGPT-GPT workflow predates the now-
    # fully-automated Traveler/CME/Alt-Matrix system and doesn't fit it.
    # Route stays defined so no dangling crash for the URL/old bookmarks,
    # matching the established /suite/lti retirement pattern below.
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    return RedirectResponse(url="/suite/dashboard", status_code=303)

@app.get("/suite/battle-control")
async def battle_control_page(request: Request, db: Session = Depends(get_db)):
    # Retired alongside /suite above -- its only distinct card WAS Session
    # Control; the other three (Radar, Indicators, Profile) just duplicated
    # nav.html links. Same redirect treatment, same reasoning.
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    return RedirectResponse(url="/suite/dashboard", status_code=303)

# /suite/research-lab removed 2026-08-30 -- research_lab.py archived, real
# backtest validation lives in the Kabroda AI Brain repo now.

@app.get("/suite/radar")
async def radar_page(request: Request, db: Session = Depends(get_db)):
    # Public, 2026-08-27, Andy's direct instruction: "let anyone go to the radar
    # and use it for what it's built for." Safe to open -- the page itself has
    # zero server-rendered template variables (pure static HTML/JS, confirmed
    # by grep before this change) and both APIs it calls
    # (/api/radar/snapshot, /api/radar/scan) were already public/unauthenticated
    # by design (same pattern as /api/gravity/scan, see this file's own header
    # comment on that endpoint). This login gate was never protecting the
    # underlying data -- only the convenience of viewing the page.
    ctx = get_user_context(request, db)
    return _template_or_fallback(request, templates, "market_radar.html", ctx)

@app.get("/suite/gravity-map")
async def gravity_map_page(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    return _template_or_fallback(request, templates, "gravity_map.html", ctx)

# /suite/confluence + confluence.html removed 2026-08-30 -- presented the
# old confluence vote-tally/JEWEL signal as if it mattered. Gone, not
# archived-in-place, per Andy's call (see mtf_confluence_scanner.py).

@app.get("/suite/dashboard")
async def suite_dashboard_page(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    return _template_or_fallback(request, templates, "suite_dashboard.html", ctx)

@app.get("/suite/lti")
async def lti_page(request: Request, db: Session = Depends(get_db)):
    # KULTI LTI page pulled 2026-07-08 -- design mixed trading-system paradigms
    # into what should be a from-first-principles investing system. See
    # WORK_LOG.md. Route stays defined so no dangling crash for the URL, but
    # fully inert until rebuilt -- matching the /register closure pattern.
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    return RedirectResponse(url="/suite/dashboard", status_code=303)


@app.post("/api/lti/protocol")
async def save_lti_protocol(request: Request, db: Session = Depends(get_db)):
    # Pulled alongside GET /suite/lti -- see note above.
    return JSONResponse({"ok": False, "error": "KULTI is being rebuilt."}, status_code=410)


# Macro War Room page (GET /suite/macro-war-room) removed 2026-09-23 -- Andy's
# call during the strategic site audit ("there's really no reason to have any
# of that kind of stuff anymore"). Confirmed safe by a dedicated dependency
# check before removal: its two halves were the "CCO Desk" brief panel
# (100% CampaignLog/V2-lineage data, would have gone stale the moment V2's
# decision path stops writing that table) and a client-side Gravity KPI grid
# that already duplicates templates/gravity_map.html (which stays -- Andy's
# own call, "a usable tool on its own"). The run_mas_analysis() trigger this
# route used to fire was a REDUNDANT third call path -- battlebox_pipeline.py
# (on every fresh lock) and the Senior Analyst restart-recovery scheduler
# already fire the same shared function; removing this route's own call site
# does not affect TradePlan or TravelerPlan creation at all. Nothing else
# referenced this route or its template (grepped, including tests/ -- zero
# hits). Full trail: AGENT_LOG.md 2026-09-23, V2_RETIREMENT_MAP.md.

# --- NARRATIVE / JEWEL DATA ENDPOINT ---
@app.get("/api/narrative/latest")
async def api_narrative_latest(symbol: str = "BTC/USDT"):
    """
    Single endpoint serving War Room, Market Radar Panel 00, and Gravity Map sidebar.
    No authentication required — data is not sensitive.

    2026-08-28: narrative/wave sourcing changed. MacroNarrativeLog's
    senior_analyst rows stopped being written this session (narrative_text had
    been permanently empty since the Senior Analyst LLM step was removed;
    tactical_text duplicated what CampaignLog already has). elliott_wave_specialist
    rows stopped 2026-08-17 (writer archived) -- the "wave" field had been
    silently serving month-stale data as if current. Andy's call: archive this
    concept, rebuild it properly in Kabroda AI Brain (needs continuous live
    watching, not a once-a-day hardcoded write). wave is always null so
    the front-end's existing `if (!data.wave)` fallback hides the section
    cleanly instead of showing stale content forever.

    2026-09-26 (independent audit finding, V2 Crown retirement follow-up):
    tactical_text used to read CampaignLog.mas_executive_brief directly --
    that was fine when this comment called CampaignLog "the real, canonical
    source," but CampaignLog's only writer (decision_engine.py, the V2 gate)
    was deleted 2026-09-24. Nothing has set CampaignLog.is_canonical=True
    since, so this endpoint was serving the SAME permanently-frozen
    pre-retirement brief forever to three live public pages -- the exact
    "showing stale content forever" anti-pattern this function's own wave/
    jewel retirement already correctly avoided. tactical_text is now always
    null too, same treatment, same reasoning: the front-end fallback hides
    the section cleanly instead of lying about freshness.
    """
    db_sym = symbol.replace("USDT", "/USDT") if "/" not in symbol else symbol

    # analyst_row / CampaignLog read removed 2026-09-26 -- see docstring.
    # jewel_row / JewelSnapshotLog read removed 2026-08-30 -- jewel_specialist.py
    # (the only writer) is archived, nothing populates this table anymore.
    # "jewel": null below so the front-end's existing !data.jewel fallback
    # hides that panel cleanly instead of showing frozen data forever.
    return JSONResponse({
        "ok": True,
        "symbol": db_sym,
        "date_key": None,
        "narrative": {
            "narrative_text":   None,  # no longer generated -- see docstring
            "tactical_text":    None,  # no longer generated -- see docstring
            "performance_note": None,
            "date_key":         None,
        },
        "wave": None,  # elliott_wave_specialist writer archived 2026-08-17 -- see docstring
        "jewel": None,  # JEWEL system retired 2026-08-30 -- see comment above
    })


# --- GRAVITY API ENDPOINT ---
@app.get("/api/gravity/scan")
async def api_gravity_scan(symbol: str = "BTC/USDT"):
    print(f"[GRAVITY] scan called for {symbol}")
    print("[GRAVITY] calling fetch_live_daily")
    candles_1d = await battlebox_pipeline.fetch_live_daily(symbol, limit=30)
    print(f"[GRAVITY] got {len(candles_1d)} daily candles")
    print("[GRAVITY] calling fetch_live_15m")
    candles_15m = await battlebox_pipeline.fetch_live_15m(symbol, limit=300)
    print(f"[GRAVITY] got {len(candles_15m)} 15m candles")
    kde_data = gravity_math.calculate_gravity_kde(symbol)
    macro_fibs = gravity_math.calculate_macro_fibs(candles_1d, candles_15m)
    print(f"[GRAVITY] chart_data length: {len(macro_fibs.get('chart_data', []))}")
    return JSONResponse({
        "ok": True,
        "symbol": symbol,
        "kde_data": kde_data,
        "macro_fibs": macro_fibs
    })


# /api/confluence removed 2026-08-30 -- exposed the old confluence vote-tally
# plus two different, "un-reconciled" (its own docstring's word) weekly-trend
# definitions side by side. Exactly the kind of silent-conflict surface Andy
# wants zero of anywhere near the 15M decision. Gone, not archived-in-place.


# /api/radar/snapshot removed 2026-09-24 (V2 Crown retirement, Step 3f-i) --
# the old Phase-1-of-two-phase-render endpoint (CampaignLog verdict + TF
# system verdicts + market_radar.py daily-regime helpers). Replaced by
# GET /api/radar/traveler-snapshot (Step 1, already live) -- this route's
# own docstring pointed callers at /api/radar/scan/"/api/admin/trade-plan-
# status" as its live-data companions, both also removed in this same pass.


@app.get("/api/radar/traveler-snapshot")
async def api_radar_traveler_snapshot(db: Session = Depends(get_db)):
    """Step 1 of the V2 Crown retirement + radar rebuild (CLAUDE.md
    "Strategic Direction", V2_RETIREMENT_MAP.md) -- the Traveler-native
    replacement for this file's own /api/radar/snapshot above. Public, no
    login, same as every other /api/radar/* route (main.py:761-771's own
    "let anyone use the radar" precedent) -- pure DB reads via
    traveler_radar.py, zero decision_engine.py/CampaignLog dependency.

    Ships alongside the old /api/radar/snapshot + /api/radar/scan (not a
    replacement of them yet) so the rebuilt radar frontend has a working
    data source to cut over to before V2's routes are deleted in that
    plan's Step 3 -- see traveler_radar.py's own module docstring for the
    full reasoning, including why a pre-cross request gets levels-only
    with `plan: null` rather than a speculative directional dossier.

    2026-09-26 (real production incident): this route had no try/except at
    all -- a DB error here (the mas_completed_at DATETIME/TIMESTAMP bug,
    see database.py's own fix comment) propagated as an unhandled 500 with
    a non-JSON body, which market_radar.html's loadTravelerRadar() catch
    block can't parse, so it fell through to its hardest-coded failure
    state ("RADAR LOAD FAILED. Check server logs."). Wrapped now, matching
    /api/live-price's own established graceful-degradation pattern just
    above this route: a well-formed `{"ok": false}` JSON body instead
    routes the frontend into its existing "ENGINE CALIBRATING / STANDBY"
    state (snap.ok falsy -> the !snap.ok branch), a materially better
    failure mode for a public page than an unhandled crash -- this does
    not fix a root cause (that's database.py's job), it only stops a
    future unrelated DB hiccup from painting this exact page red again."""
    try:
        return JSONResponse(traveler_radar.get_public_traveler_snapshot(db))
    except Exception as e:
        print(f"[RADAR] traveler-snapshot failed: {e}")
        return JSONResponse({"ok": False, "error": str(e), "locked": False, "symbol": "BTCUSDT"})


@app.get("/api/radar/alt-matrix-snapshot")
async def api_radar_alt_matrix_snapshot(db: Session = Depends(get_db)):
    """Alt Matrix's own public radar feed -- Step 5. Public, no login,
    same openness precedent as /api/radar/traveler-snapshot and
    /api/gravity/scan above. Pure DB reads via alt_matrix_radar.py, zero
    import of/call into any Traveler module or table (BTC Iron Wall
    applies to display code too). Same graceful-degradation wrapping as
    the traveler route above -- a DB hiccup here must never surface as a
    raw, unparseable 500 to the frontend."""
    try:
        return JSONResponse(alt_matrix_radar.get_public_alt_matrix_snapshot(db))
    except Exception as e:
        print(f"[RADAR] alt-matrix-snapshot failed: {e}")
        return JSONResponse({"ok": False, "error": str(e), "symbols": {}})


@app.get("/api/radar/cme-snapshot")
async def api_radar_cme_snapshot(db: Session = Depends(get_db)):
    """CME's own public radar feed, mirroring the Alt Matrix route above
    exactly. Pure DB reads via cme_radar.py, zero import of/call into any
    other subsystem's module or table."""
    try:
        return JSONResponse(cme_radar.get_public_cme_snapshot(db))
    except Exception as e:
        print(f"[RADAR] cme-snapshot failed: {e}")
        return JSONResponse({"ok": False, "error": str(e), "symbols": {}})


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


@app.get("/api/live-price")
async def api_live_price():
    """Lightweight BTC price tick — single candle fetch, no macro math."""
    try:
        candles = await battlebox_pipeline.fetch_live_5m("BTCUSDT", limit=1)
        if not candles:
            return JSONResponse({"ok": False, "price": 0})
        last = candles[-1]
        return JSONResponse({"ok": True, "price": float(last["close"]), "time": int(last["time"])})
    except Exception as e:
        return JSONResponse({"ok": False, "price": 0, "error": str(e)})


# /api/research/chat-mas + MASChatPayload removed 2026-08-30 -- Andy's call:
# no LLM tied to Kabroda's cost path, period. interrogate_cro() was already
# a stub (disabled 2026-08-17, zero live cost), so this was dead weight
# giving the false impression a working chat feature sat behind it. That job
# belongs to Kabroda AI Brain now, a dedicated conversational tool, not a
# second, smaller version of it living inside kabroda.com.

# /api/research/audit-intel (the Intel Auditor) removed 2026-08-30 -- Andy's
# call: gone entirely, one of several LLM-based tools removed this session
# (an agent_core._call_agent() call per use, real cost), and its methodology
# had gone stale under this session's rebuild: it gated on gravity walls as
# BLOCKED/HIGH_RISK/CLEAR (gravity is a decoupled reference page now, not a
# decision input) and recalculated targets with a third, different formula
# from both the old and new measured-move math. See kabroda_mas_flow.py for
# the removed audit_foreign_intel_pipeline()/IntelAuditReport/
# INTEL_AUDITOR_SYSTEM_PROMPT for the removed audit pipeline (the UI panel
# that called this route lived in the Macro War Room page, itself removed
# 2026-09-23 -- see this file's own removal comment further up).

# --- AGENT COST INFRASTRUCTURE (PHASE 1) ---

# /api/admin/run-audit removed 2026-09-23 (V2 Crown retirement, Audit-AI
# surface retirement) -- already effectively dead before this removal: its
# `import harness.audit_runner` target was archived 2026-08-17, so every
# call threw ModuleNotFoundError, caught by its own except and returned as
# a 500. Zero frontend caller either way.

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


# /api/admin/test-notify-trade-plan and /api/admin/trade-plan-status
# removed 2026-09-24 (V2 Crown retirement, Step 3f-i) -- both were
# TradePlan-only diagnostics (one fired trade_plan_notify.py test emails
# from a real row, the other surfaced TradePlan's intraday state machine
# for admin visibility). Their Traveler-native counterpart,
# /api/admin/traveler-plan-status, already covers the same "live plan
# state for admin visibility" need and is untouched below.


@app.get("/api/admin/traveler-plan-status")
async def api_admin_traveler_plan_status(request: Request, db: Session = Depends(get_db)):
    """CC_WORK_ORDER_RADAR_PLAN_PANEL.md work item 2 -- the GATE_TRAVELER
    counterpart to /api/admin/trade-plan-status above. Same read-only,
    admin-only, staleness-indicator pattern.

    2026-09-23: the original "Status + levels only -- no management-walk
    detail, D3 internals stay in the executor admin" scope note (this
    docstring's own prior text) is deliberately REVERSED here, not an
    oversight -- Andy's own ask, part of the strategic site audit's radar-
    rebuild-around-Traveler-communication work: the D3 close (the single
    terminal management event MGMT_E1_STACK ever produces -- no partial
    T1 leg, see mgmt_e1_stack.py's own header) now also shows on this same
    panel, via the `mgmt_*` fields below. Extending this one route rather
    than adding a second admin route over the same object: this codebase
    has exactly one admin status route per entity today, and the real
    "stays in the executor admin" destination the old note meant is
    `/api/executor/orders` (a different audience -- login-only, per-
    account), not a second admin-only route for this same panel/poll
    cadence.

    `mgmt_*` fields are sourced from ONE ExecutorOrder linked to this
    TravelerPlan -- preferring a LIVE-mode order if one exists for this
    journey, else the most recent DRY_RUN order, NEVER a blind "last
    inserted" pick. This matters because ExecutorOrder's real unique
    constraint is (traveler_plan_id, account_id), not just traveler_plan_id
    -- multiple accounts can each get their own order against the same
    journey by design (executor_engine.py::process_traveler_fill() loops
    every active account), so a naive order_by(id.desc()).first() could
    silently flip between accounts. Same class of radar-mislead risk this
    route already fixed once (any_account_live, 2026-09-22) -- mirrored
    here, not reinvented. All mgmt_* fields are None when no ExecutorOrder
    exists yet for this journey (graceful degradation, matching this
    route's own existing style elsewhere).

    Deliberately NOT scoped to today's date_key, unlike the TradePlan
    query above -- TravelerPlan's own design allows a WAITING_TOUCH
    journey to span up to 7 days (traveler_plan_engine.py's own header:
    "a row can poll across multiple days, unlike TradePlan's WAITING"). A
    literal date_key == today filter would go blank on day 2+ of an
    active, still-live journey -- a real case in production as of
    2026-09-19 (TravelerPlan id 2, crossed 09-18, still WAITING_TOUCH
    on 09-19). Returns the single most-recently-touched row instead, which
    is always the current journey regardless of which day it started.

    2026-09-22: each row also carries `any_account_live` -- a real,
    freshly-queried check (not a cached/hardcoded assumption) of whether
    any active ExecutorAccount is actually running GATE_TRAVELER in LIVE
    mode right now. Added so the radar panel can show a genuine LIVE
    indicator instead of a fixed "DRY_RUN" label that would have gone
    stale the moment an account was flipped LIVE (audit Finding 2
    follow-up, AGENT_LOG.md same date)."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)

    from database import TravelerPlan as _TravelerPlan
    from database import ExecutorAccount as _ExecutorAccount
    from database import ExecutorOrder as _ExecutorOrder
    row = db.query(_TravelerPlan).order_by(_TravelerPlan.id.desc()).first()

    # 2026-09-22 audit Finding 2 follow-up (Andy's own question: will the
    # radar mislead once we go live?): GATE_TRAVELER stopped being
    # structurally DRY_RUN-only 2026-09-20 (c7243ef) -- a LIVE-mode account
    # with this profile places real orders today. The panel used to
    # hardcode "DRY_RUN" in its header with no way to know if that was
    # still true. Real, cheap, read-only check instead of a fixed label:
    # is any active account actually running GATE_TRAVELER in LIVE mode
    # right now? Same thin-surface pattern as the rest of this route --
    # read DB state only, no exchange call.
    # gate_profile.is_(None) included alongside the exact-string match --
    # a real gap found 2026-09-24 (V2 Crown retirement, Step 3f-iv):
    # executor_accounts.gate_profile_of()'s own fallback for a NULL
    # column flipped from GATE_V2 to GATE_TRAVELER (the only profile
    # left), but this raw SQL filter never went through that function --
    # a never-explicitly-configured LIVE account (gate_profile still
    # NULL) is a real GATE_TRAVELER account by that resolution, but NULL
    # never matches an exact "GATE_TRAVELER" string filter in SQL.
    any_account_live = db.query(_ExecutorAccount).filter(
        _ExecutorAccount.is_active == True,
        or_(_ExecutorAccount.gate_profile == "GATE_TRAVELER", _ExecutorAccount.gate_profile.is_(None)),
        _ExecutorAccount.mode == "LIVE",
    ).first() is not None

    now_utc = datetime.now(timezone.utc)

    def _seconds_stale(dt):
        if dt is None:
            return None
        d = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        return round((now_utc - d).total_seconds(), 1)

    def _select_mgmt_fields(plan_id: int, is_rearm: bool) -> dict:
        """2026-09-23 -- the D3 management detail this route also surfaces.
        Prefer a LIVE-mode order for this journey; only fall back to the
        most recent DRY_RUN order if no LIVE one exists. Never a blind
        order_by(id.desc()).first() across both modes.

        is_rearm (2026-10-06, R1 re-arm): REAL bug fix -- without this
        filter, a re-arm order's always-higher id would silently win the
        selection the moment one existed, making the PRIMARY order's own
        final state vanish from this route. Called twice below (is_rearm
        False then True), one real field set each, never conflated."""
        prefix = "rearm_mgmt" if is_rearm else "mgmt"
        mgmt_order = (
            db.query(_ExecutorOrder)
            .filter(_ExecutorOrder.traveler_plan_id == plan_id, _ExecutorOrder.mode == "LIVE", _ExecutorOrder.is_rearm == is_rearm)
            .order_by(_ExecutorOrder.id.desc()).first()
            or db.query(_ExecutorOrder)
            .filter(_ExecutorOrder.traveler_plan_id == plan_id, _ExecutorOrder.mode == "DRY_RUN", _ExecutorOrder.is_rearm == is_rearm)
            .order_by(_ExecutorOrder.id.desc()).first()
        )
        if mgmt_order is None:
            return {
                f"{prefix}_mode": None, f"{prefix}_state": None,
                f"{prefix}_entry_fill_price": None, f"{prefix}_entry_fill_time": None,
                f"{prefix}_exit_reason": None, f"{prefix}_exit_price": None, f"{prefix}_exit_time": None,
                f"{prefix}_realized_pnl_r": None, f"{prefix}_c5_fired": None, f"{prefix}_bbwp_fired": None,
                f"{prefix}_exit_approximated": False,
            }
        return {
            f"{prefix}_mode": mgmt_order.mode,
            f"{prefix}_state": mgmt_order.management_state,
            f"{prefix}_entry_fill_price": mgmt_order.entry_fill_price,
            f"{prefix}_entry_fill_time": mgmt_order.entry_fill_time.isoformat() if mgmt_order.entry_fill_time else None,
            f"{prefix}_exit_reason": mgmt_order.exit_reason,
            f"{prefix}_exit_price": mgmt_order.exit_price,
            f"{prefix}_exit_time": mgmt_order.exit_time.isoformat() if mgmt_order.exit_time else None,
            f"{prefix}_realized_pnl_r": mgmt_order.realized_pnl_r,
            f"{prefix}_c5_fired": mgmt_order.c5_fired,
            f"{prefix}_bbwp_fired": mgmt_order.bbwp_fired,
            # Computed here, not a stored column -- exit_reason alone
            # fully and permanently determines this (the fixed 5-value
            # MGMT_E1_STACK mapping: STOP/T1 are always real fills on
            # both lineages; C5_EXIT/BBWP_EXIT/TIME are only ever
            # approximated on LIVE, via _market_close_traveler_order()'s
            # own approximated=True -- DRY_RUN's own exit price is
            # always candle-sourced and deterministic, never approximated).
            f"{prefix}_exit_approximated": (
                mgmt_order.mode == "LIVE" and mgmt_order.exit_reason in ("C5_EXIT", "BBWP_EXIT", "TIME")
            ),
        }

    out = []
    if row is not None:
        mgmt_fields = _select_mgmt_fields(row.id, is_rearm=False)
        rearm_mgmt_fields = _select_mgmt_fields(row.id, is_rearm=True)

        out.append({
            "id": row.id, "symbol": row.symbol, "session_id": row.session_id, "date_key": row.date_key,
            "status": row.status, "direction": row.direction,
            "breakout_trigger": row.breakout_trigger, "breakdown_trigger": row.breakdown_trigger,
            "stop_price": row.stop_price, "t1_price": row.t1_price,
            "cross_time": row.cross_time.isoformat() if row.cross_time else None,
            "cross_price": row.cross_price,
            "rsi_4h_at_lock": row.rsi_4h_at_lock,   # v2-style audit/display value only -- NOT what the skip/F_A read
            "rsi_4h_at_cross": row.rsi_4h_at_cross,  # the measured-basis value the skip and F_A actually use
            "tercile_skipped": row.tercile_skipped,
            "fill_time": row.fill_time.isoformat() if row.fill_time else None,
            "fill_price": row.fill_price,
            "journey_cap_at": row.journey_cap_at.isoformat() if row.journey_cap_at else None,
            "last_transition_reason": row.last_transition_reason,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "seconds_since_update": _seconds_stale(row.updated_at),
            "any_account_live": any_account_live,
            **mgmt_fields,
            # R1 re-arm (2026-10-06) -- a SEPARATE field set, never
            # conflated with the primary's own fields above.
            "rearm_status": row.rearm_status,
            "rearm_cross_time": row.rearm_cross_time.isoformat() if row.rearm_cross_time else None,
            "rearm_cross_price": row.rearm_cross_price,
            "rearm_rsi_4h_at_cross": row.rearm_rsi_4h_at_cross,
            "rearm_tercile_skipped": row.rearm_tercile_skipped,
            "rearm_fill_time": row.rearm_fill_time.isoformat() if row.rearm_fill_time else None,
            "rearm_fill_price": row.rearm_fill_price,
            "rearm_entry_expires_at": row.rearm_entry_expires_at.isoformat() if row.rearm_entry_expires_at else None,
            "rearm_last_transition_reason": row.rearm_last_transition_reason,
            **rearm_mgmt_fields,
        })

    return JSONResponse({"ok": True, "server_time": now_utc.isoformat(), "rows": out})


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
    ExecutorAccount as _ExecutorAccount, ExecutorOrder as _ExecutorOrder,
    ExecutorAuditLog as _ExecutorAuditLog, ExecutorGlobalConfig as _ExecutorGlobalConfig,
    ExecutorSizingPolicy as _ExecutorSizingPolicy, AltMatrixConfig as _AltMatrixConfig,
    CMEConfig as _CMEConfig, CoreSwitchConfig as _CoreSwitchConfig, CoreSwitchDay as _CoreSwitchDay,
)


@app.get("/api/admin/traveler-plan-orders/{traveler_plan_id}")
async def api_admin_traveler_plan_orders(traveler_plan_id: int, request: Request, db: Session = Depends(get_db)):
    """Admin-only, read-only. ALL ExecutorOrder rows for one TravelerPlan,
    across every account -- /api/admin/traveler-plan-status's own
    _select_mgmt_fields() deliberately picks only ONE 'best' order per
    plan (LIVE preferred over DRY_RUN), which is right for that panel's
    own purpose but cannot confirm multiple real accounts' orders
    independently. Added 2026-11-05 for exactly that need: confirming,
    for real, that a fix actually took effect across every account it
    should have -- not assumed from the fix shipping."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    try:
        rows = db.query(_ExecutorOrder).filter_by(traveler_plan_id=traveler_plan_id).order_by(_ExecutorOrder.account_id).all()
        out = []
        for o in rows:
            account = db.query(_ExecutorAccount).filter_by(id=o.account_id).first()
            out.append({
                "order_id": o.id, "account_id": o.account_id,
                "account_label": account.label if account is not None else None,
                "mode": o.mode, "direction": o.direction,
                "management_state": o.management_state,
                "entry_exchange_order_id": o.entry_exchange_order_id,
                "entry_fill_price": o.entry_fill_price,
                "close_reason": o.close_reason, "closed_at": o.closed_at.isoformat() if o.closed_at else None,
                "exit_reason": o.exit_reason, "exit_price": o.exit_price,
            })
        return JSONResponse({"ok": True, "traveler_plan_id": traveler_plan_id, "orders": out})
    except Exception as e:
        print(f"[ADMIN] traveler-plan-orders failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)})
import executor_accounts as _executor_accounts
import executor_control as _executor_control
import executor_plan_builder as _executor_plan_builder
import executor_sizing as _executor_sizing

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


def _resolve_tradovate_is_demo(request: Request, account: "_ExecutorAccount") -> bool:
    """Shared by the two diagnostic Tradovate routes (test-connection,
    tradovate-accounts lookup). Defaults to the account's own stored
    tradovate_is_demo (e.g. True for an MFFU evaluation account, which
    trades against Tradovate's demo gateway, not live) -- an explicit
    ?demo=true/?demo=false query param overrides it for one-off diagnostics
    without touching the stored setting. cme_executor._client_for(), the
    real order-placement path, has no query param at all and reads
    account.tradovate_is_demo directly -- found and fixed 2026-11-04,
    before this it was hardcoded to is_demo=False with no account-level
    override of any kind."""
    demo_param = request.query_params.get("demo", "").strip().lower()
    if demo_param in ("1", "true", "yes"):
        return True
    if demo_param in ("0", "false", "no"):
        return False
    return bool(account.tradovate_is_demo)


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


class AltMatrixConfigRequest(BaseModel):
    """Either field omitted leaves it unchanged, same independent-field
    convention as ExecutorProfileChangeRequest below. On first touch for
    an account with no AltMatrixConfig row yet, the row is created with
    the schema's own defaults (both True) before any provided override
    is applied."""
    sol_enabled: Optional[bool] = None
    eth_enabled: Optional[bool] = None


class CoreSwitchConfigRequest(BaseModel):
    """Omitted fields stay unchanged. enabled=True on an account not yet
    dedicated to Core Switch needs confirm="DEDICATE": it sets the account's
    market_type to CORE_SWITCH, which takes it out of the Traveler
    (executor_engine._process_traveler_account). allocation_usd can only
    change while the system is flat (it resets the book and its high-water
    mark). resume=True clears a drawdown pause."""
    enabled: Optional[bool] = None
    allocation_usd: Optional[float] = None
    drawdown_pause_pct: Optional[float] = None
    resume: Optional[bool] = None
    confirm: Optional[str] = None


class CMEConfigRequest(BaseModel):
    """Same independent-field, omitted-leaves-unchanged convention as
    AltMatrixConfigRequest above. On first touch for an account with no
    CMEConfig row yet, the row is created with the schema's own defaults
    before any provided override is applied."""
    mnq_enabled: Optional[bool] = None
    mes_enabled: Optional[bool] = None
    daily_risk_budget_usd: Optional[float] = None
    contracts_cap: Optional[int] = None
    trailing_dd_limit_usd: Optional[float] = None
    profit_target_usd: Optional[float] = None


class TradovateAccountInfoRequest(BaseModel):
    """The two fields cme_tradovate_client.TradovateClient needs beyond
    username/password: the real numeric Tradovate accountId (required --
    get_balance()/get_positions() both filter on it; left unset it
    silently queries/filters on 0, which looks like a false "zero
    balance, no positions" success rather than a real error) and the
    display name shown on notifications."""
    tradovate_account_id: int
    tradovate_account_name: Optional[str] = None
    tradovate_is_demo: Optional[bool] = None
    execution_provider: Optional[str] = None     # None/"tradovate" (default) | "crosstrade"
    crosstrade_account_id: Optional[str] = None


class ExecutorModeChangeRequest(BaseModel):
    mode: str
    confirm: Optional[str] = None


class ExecutorProfileChangeRequest(BaseModel):
    """Phase 2 Ruling A (AGENT_LOG.md, Kabroda AI Brain repo, 2026-09-15
    22:10 CT) -- either field omitted leaves it unchanged (independent
    gate/management selection, same as executor_accounts.set_account_
    profile()'s own signature). confirm is only checked when the account
    is already LIVE and this is a real change -- see that function."""
    gate_profile: Optional[str] = None
    mgmt_profile: Optional[str] = None
    confirm: Optional[str] = None


class ExecutorAssumedBalanceRequest(BaseModel):
    """CC_WORK_ORDER_ASSUMED_BALANCE.md (2026-09-16) -- null clears it."""
    assumed_balance_usd: Optional[float] = None


class ExecutorRiskStateUpdateRequest(BaseModel):
    risk_last_usd: Optional[float] = None
    risk_floor_usd: Optional[float] = None
    risk_cap_usd: Optional[float] = None
    compounding_factor: Optional[float] = None


class ExecutorSizingPolicyUpdateRequest(BaseModel):
    """All fields optional -- this is a PARTIAL update. A field must be
    explicitly present in the JSON body (even as `null`, to clear it) to
    take effect; an omitted field is left untouched on the existing row.
    Routes below use body.model_dump(exclude_unset=True) specifically to
    preserve that distinction (an omitted field is NOT the same as an
    explicit null here, unlike ExecutorRiskStateUpdateRequest above)."""
    preset_name: Optional[str] = None
    base_risk_usd: Optional[float] = None
    base_risk_pct: Optional[float] = None
    roll_in_pct: Optional[float] = None
    cap_abs_usd: Optional[float] = None
    cap_pct: Optional[float] = None
    tier_threshold_usd: Optional[float] = None
    tier_flat_usd: Optional[float] = None
    band_step_usd: Optional[float] = None
    band_risk_per_step_usd: Optional[float] = None
    band_below_pct: Optional[float] = None
    band_max_risk_usd: Optional[float] = None
    derisk_n: Optional[int] = None
    derisk_factor: Optional[float] = None


class ExecutorTradeResultRequest(BaseModel):
    pnl_usd: float
    trade_plan_id: Optional[int] = None


class ExecutorLiveOrdersEnableRequest(BaseModel):
    reason: str
    confirm: str


# TinyTestPlaceRequest/TinyTestPartialCloseRequest/TinyTestConfirmOnlyRequest/
# TinyTestPlaceT1LimitRequest/TinyTestPlaceT1T3LimitsRequest removed
# 2026-09-23 along with the tiny-test routes that used them (V2 Crown
# retirement, executor_mechanism_test.py retired alongside V2).


def _serialize_account(account: "_ExecutorAccount", db: Session) -> Dict[str, Any]:
    # Credential fields are NEVER included, on purpose -- not even a
    # masked/truncated form.
    # P0-2 (CC_WORK_ORDER_LIVE_DAY_2026-09-19.md): sizing_confirmed exposes
    # the SAME real gate set_account_mode()'s own DRY_RUN->LIVE check
    # already enforces (policy.preset_name not in (None, "steady_grow",
    # "conservative")) -- account 11 (dawson_bitu) is a real, live example
    # today: still steady_grow since its 09-06 init, silently blocking
    # every real order it would otherwise place, with nothing in the UI
    # ever telling Andy this is why. Read-only flag, no new gate -- the
    # real enforcement already lives in executor_engine.py/set_account_
    # mode(); this just stops it from being invisible.
    policy = _executor_accounts.get_or_init_sizing_policy(db, account)
    return {
        "id": account.id, "user_id": account.user_id, "label": account.label,
        "exchange": account.exchange, "mode": account.mode, "is_active": account.is_active,
        "kill_switch_engaged": account.kill_switch_engaged,
        "kill_switch_reason": account.kill_switch_reason,
        "margin_mode": account.margin_mode, "leverage_baseline": account.leverage_baseline,
        "assumed_balance_usd": account.assumed_balance_usd,
        "tradovate_account_id": account.tradovate_account_id,
        "tradovate_account_name": account.tradovate_account_name,
        "tradovate_is_demo": bool(account.tradovate_is_demo),
        "execution_provider": account.execution_provider or "tradovate",
        "crosstrade_account_id": account.crosstrade_account_id,
        "has_credentials": bool(account.api_key_encrypted),
        "credential_set_at": account.credential_set_at.isoformat() if account.credential_set_at else None,
        # Phase 2 (2026-09-15): the RESOLVED profile (gate_profile_of()/
        # mgmt_profile_of(), never the raw nullable column) -- a brand-new
        # or never-touched account reads as today's exact v2 behavior.
        "gate_profile": _executor_accounts.gate_profile_of(account),
        "mgmt_profile": _executor_accounts.mgmt_profile_of(account),
        # 2026-11-11 (page-audit finding): this used to always read the
        # crypto sizing-policy preset, even on a Tradovate/CME account --
        # which has no sizing policy at all, so the badge showed "SIZING
        # NOT CONFIRMED" on every CME account permanently, regardless of
        # whether CMEConfig was ever filled in. Mirrors set_account_mode()'s
        # own `(account.exchange or "").strip().lower() == "tradovate"`
        # branch (executor_accounts.py) -- same CME-correct question
        # ("has a real risk config ever been explicitly saved"), not the
        # crypto-only preset check.
        "sizing_confirmed": (
            _cme_sizing_confirmed(db, account)
            if (account.exchange or "").strip().lower() == "tradovate"
            else _executor_accounts.sizing_preset_confirmed(policy)
        ),
    }


def _cme_sizing_confirmed(db: Session, account: "_ExecutorAccount") -> bool:
    cfg = db.query(_CMEConfig).filter_by(account_id=account.id).first()
    return cfg is not None and cfg.contracts_cap > 0 and cfg.daily_risk_budget_usd > 0


@app.get("/api/admin/alt-matrix-status")
async def api_admin_alt_matrix_status(request: Request, db: Session = Depends(get_db)):
    """Alt Matrix's own admin status surface -- Step 5, the counterpart to
    /api/admin/traveler-plan-status above. Admin-only (same ctx["is_admin"]
    check that route uses, not mere login) -- unlike /api/executor/
    accounts/* below, this is a cross-account visibility page by design
    (mirrors the Traveler admin route's own scope, not the mutual-
    isolation rule executor_owner_or_admin() enforces for account
    mutations) -- a reasonable simplification given Andy's Option A
    ruling means there's realistically one Alt Matrix account in
    production, not a multi-tenant concern today. Pure DB reads via
    alt_matrix_radar.py, zero decision logic, same graceful-degradation
    wrapping as every other radar/admin route in this file."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    try:
        return JSONResponse(alt_matrix_radar.get_admin_alt_matrix_status(db))
    except Exception as e:
        print(f"[ADMIN] alt-matrix-status failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)})


@app.get("/api/admin/cme-status")
async def api_admin_cme_status(request: Request, db: Session = Depends(get_db)):
    """CME's own admin status surface, mirroring the Alt Matrix route
    above exactly -- admin-only, pure DB reads via cme_radar.py."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    try:
        return JSONResponse(cme_radar.get_admin_cme_status(db))
    except Exception as e:
        print(f"[ADMIN] cme-status failed: {e}")
        return JSONResponse({"ok": False, "error": str(e)})


@app.get("/api/admin/cme-market-data-test")
async def api_admin_cme_market_data_test(request: Request, symbol: str = "MNQ", date_key: Optional[str] = None, db: Session = Depends(get_db)):
    """Read-only diagnostic, admin-only, zero financial risk -- the
    cme_market.py equivalent of the Tradovate/CrossTrade VERIFY AUTH routes.
    Lets Andy confirm the CrossTrade zero-lag (GetBars via St. Louis VPS)
    market-data path actually works end to end (real fetch, price shape, NY
    windowing) against a real HISTORICAL date, without waiting for
    tomorrow's live 9:30-10:00 ET window. date_key defaults to today's NY
    calendar date."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)

    import cme_market
    if not date_key:
        date_key = datetime.now(timezone.utc).astimezone(cme_market.cme_clock.NY_TZ).strftime("%Y-%m-%d")
    try:
        bars = await cme_market.fetch_calibration_1m(symbol, date_key)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    return JSONResponse({
        "ok": True, "symbol": symbol, "date_key": date_key, "bar_count": len(bars),
        "first_bar": bars[0] if bars else None, "last_bar": bars[-1] if bars else None,
    })


@app.post("/api/admin/cme-order-placement-test/{account_id}")
async def api_admin_cme_order_placement_test(account_id: int, request: Request, db: Session = Depends(get_db)):
    """Real order-placement test, admin-only -- places a genuine resting
    LIMIT bracket order on the real account, far enough from the market
    that it cannot fill. MNQ only for now -- the one symbol with a
    confirmed real recent price range (via the market-data test panel
    above: ~28,400-28,800 on 2026-11-04); don't extend to MES here until
    its own range is confirmed the same way.

    Uses Kabroda's OWN cme_executor._client_for()/cme_crosstrade_client.py
    code path directly -- NOT a manual Playground call. This is the
    point: it proves the real code that will run unattended, and removes
    the exact human-error risk (wrong box, wrong instrument, wrong order
    type) that caused a real accidental ES market-order fill earlier the
    same session when this was tested by hand. Never cancels on its own
    -- use the paired cancel route below once you've seen the response."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)

    import cme_executor
    try:
        client = cme_executor._client_for(account)
        resp = await client.place_bracket_limit_order(
            symbol="MNQ", action="Buy", qty=1,
            limit_price=25000.0, stop_price=24500.0, target_price=25500.0,
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    _executor_accounts.write_audit(
        db, "ORDER_PLACED", f"CME order-placement test for account {account.id}: {resp}",
        account_id=account.id, actor=ctx.get("email") or "unknown", detail=resp,
    )
    db.commit()
    return JSONResponse({"ok": True, "response": resp})


@app.post("/api/admin/cme-order-placement-test/{account_id}/cancel")
async def api_admin_cme_order_placement_test_cancel(account_id: int, order_id: int, request: Request, db: Session = Depends(get_db)):
    """Pairs with the route above -- cancels the resting test order by
    its real order id (from that route's response)."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Admin only."}, status_code=403)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)

    import cme_executor
    try:
        client = cme_executor._client_for(account)
        cancelled = await client.cancel_order(order_id)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    last_error = getattr(client, "last_cancel_error", None)
    _executor_accounts.write_audit(
        db, "ORDER_PLACED", f"CME order-placement test cancel for account {account.id}, order {order_id}: {cancelled} ({last_error})",
        account_id=account.id, actor=ctx.get("email") or "unknown",
        detail={"order_id": order_id, "cancelled": cancelled, "last_cancel_error": last_error},
    )
    db.commit()
    return JSONResponse({"ok": True, "cancelled": cancelled, "last_cancel_error": last_error})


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
    """"verify-auth" (2026-09-05, Andy + DeepSeek's own framing: this
    needs no live signal, run it on demand, today). Bitunix has no demo/
    paper-trading environment -- verified, see AGENT_LOG.md and
    executor_bitunix_client.py's own header -- so this is the real
    substitute: three independent REAL, READ-ONLY calls that prove the
    signing chain and credentials work, with zero financial risk. No
    order is ever placed by this route. Each call is reported
    independently (one failing doesn't hide whether the others passed) --
    genuinely useful diagnostic if the signing chain is only partially
    right (e.g. a bug specific to one endpoint's query-param shape).
    """
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    api_key, api_secret = _executor_accounts.get_decrypted_credentials(account)
    if not api_key or not api_secret:
        return JSONResponse({"ok": False, "error": "No credentials set on this account yet."}, status_code=400)

    checks = {}
    if (account.exchange or "").strip().lower() == "tradovate":
        # 2026-11-04 -- added the CrossTrade branch alongside direct
        # Tradovate once a real evaluation account (MFFU) confirmed direct
        # Tradovate API access is gated off entirely for unfunded accounts.
        # Kept as a direct client construction here (not a delegation to
        # cme_executor._client_for()) specifically so the ?demo= diagnostic
        # override below still works -- that's a test-connection-only
        # concept, not something the real trading path needs.
        provider = (account.execution_provider or "tradovate").strip().lower()
        if provider == "crosstrade":
            import cme_crosstrade_client
            if not account.crosstrade_account_id:
                return JSONResponse({"ok": False, "error": "No crosstrade_account_id set on this account yet."}, status_code=400)
            client = cme_crosstrade_client.CrossTradeClient(
                bearer_token=api_key, crosstrade_account_id=account.crosstrade_account_id,
            )
        else:
            # Tradovate: username/password reuse the same api_key/api_secret
            # columns (documented in cme_tradovate_client.py's own header).
            # is_demo defaults to the account's own stored tradovate_is_demo
            # (set via the tradovate-account-info route) -- ?demo=true/
            # ?demo=false still overrides explicitly for one-off diagnostics
            # without touching the stored account setting.
            import cme_tradovate_client
            is_demo = _resolve_tradovate_is_demo(request, account)
            client = cme_tradovate_client.TradovateClient(
                username=api_key, password=api_secret,
                account_id=account.tradovate_account_id or 0,
                account_name=account.tradovate_account_name or account.label,
                is_demo=is_demo,
            )
        # Two independent read-only calls, same "don't hide a partial
        # failure" shape as the Bitunix checks below -- applies to either
        # provider identically.
        for name, coro in (
            ("get_balance", client.get_balance()),
            ("get_positions", client.get_positions()),
        ):
            try:
                checks[name] = {"ok": True, "response": await coro}
            except Exception as e:
                checks[name] = {"ok": False, "error": str(e)}
    else:
        import executor_bitunix_client
        client = executor_bitunix_client.BitunixClient(api_key, api_secret)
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


@app.get("/api/executor/accounts/{account_id}/tradovate-accounts")
async def api_executor_list_tradovate_accounts(account_id: int, request: Request, db: Session = Depends(get_db)):
    """GET /account/list, surfaced to the admin UI -- the ONLY way to get
    the real numeric Tradovate accountId the trading API actually needs.
    Tradovate's own website only ever shows the human-readable `name`
    (e.g. "APEX6918900000001") -- there is no way to read the numeric id
    off the site itself. Read-only, no order placed, same safety class as
    test-connection."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    if (account.exchange or "").strip().lower() != "tradovate":
        return JSONResponse({"ok": False, "error": "This account's exchange is not set to tradovate."}, status_code=400)

    api_key, api_secret = _executor_accounts.get_decrypted_credentials(account)
    if not api_key or not api_secret:
        return JSONResponse({"ok": False, "error": "No credentials set on this account yet."}, status_code=400)

    import cme_tradovate_client
    client = cme_tradovate_client.TradovateClient(
        username=api_key, password=api_secret, account_id=0, account_name=account.label,
        is_demo=_resolve_tradovate_is_demo(request, account),
    )
    try:
        accounts = await client.list_accounts()
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    return JSONResponse({"ok": True, "accounts": [
        {"id": a.get("id"), "name": a.get("name"), "active": a.get("active")} for a in accounts
    ]})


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


@app.post("/api/executor/accounts/{account_id}/profile")
async def api_executor_set_account_profile(account_id: int, request: Request, body: ExecutorProfileChangeRequest, db: Session = Depends(get_db)):
    """Phase 2 Ruling A (AGENT_LOG.md, Kabroda AI Brain repo, 2026-09-15
    22:10 CT) -- the activation mechanism for GATE_TRAVELER/MGMT_E1_STACK.
    Without this route, no account could ever be switched onto the new
    profiles at all -- direct DB edits would violate the audited-action
    bar every other account mutation in this file follows. The LIVE-mode
    confirm-phrase check lives in set_account_profile() itself, not
    duplicated here -- same "one place owns the phrase" precedent as the
    mode-change route above."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    try:
        _executor_accounts.set_account_profile(
            db, account, gate_profile=body.gate_profile, mgmt_profile=body.mgmt_profile,
            by=ctx.get("email") or "unknown", confirm=body.confirm,
        )
    except ValueError as e:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.get("/api/executor/accounts/{account_id}/alt-matrix-config")
async def api_executor_get_alt_matrix_config(account_id: int, request: Request, db: Session = Depends(get_db)):
    """Read counterpart to the POST route below -- same ownership check.
    Deliberately does NOT create a row on a plain read (unlike the POST
    route's own lazy-init-on-write idiom) -- a page load should never
    have a side effect; reports the schema's own defaults (both True)
    for an account with no row yet, matching what a real row would
    contain the moment it's first created."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    cfg = db.query(_AltMatrixConfig).filter_by(account_id=account_id).first()
    return JSONResponse({"ok": True, "config": {
        "account_id": account_id,
        "sol_enabled": cfg.sol_enabled if cfg is not None else True,
        "eth_enabled": cfg.eth_enabled if cfg is not None else True,
    }})


@app.post("/api/executor/accounts/{account_id}/alt-matrix-config")
async def api_executor_set_alt_matrix_config(account_id: int, request: Request, body: AltMatrixConfigRequest, db: Session = Depends(get_db)):
    """Alt Matrix's own per-account enable toggle -- Step 5. Same
    ownership-based auth as every other account mutation route above
    (_executor_owner_or_admin -- full mutual isolation between users on
    the executor domain, not an admin-everywhere check). Lazily creates
    the AltMatrixConfig row on first touch, matching executor_accounts.
    get_or_init_sizing_policy()'s own established lazy-init idiom for a
    brand-new per-account config table."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    cfg = db.query(_AltMatrixConfig).filter_by(account_id=account_id).first()
    if cfg is None:
        cfg = _AltMatrixConfig(account_id=account_id)
        db.add(cfg)
        db.flush()
    if body.sol_enabled is not None:
        cfg.sol_enabled = body.sol_enabled
    if body.eth_enabled is not None:
        cfg.eth_enabled = body.eth_enabled
    db.commit()
    return JSONResponse({"ok": True, "config": {
        "account_id": cfg.account_id, "sol_enabled": cfg.sol_enabled, "eth_enabled": cfg.eth_enabled,
    }})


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


def _cme_config_dict(cfg: Optional["_CMEConfig"], account_id: int) -> Dict[str, Any]:
    defaults = {"mnq_enabled": True, "mes_enabled": True, "daily_risk_budget_usd": 350.0,
                "contracts_cap": 3, "trailing_dd_limit_usd": 2000.0, "profit_target_usd": 3000.0}
    if cfg is None:
        return {"account_id": account_id, **defaults}
    return {
        "account_id": cfg.account_id, "mnq_enabled": cfg.mnq_enabled, "mes_enabled": cfg.mes_enabled,
        "daily_risk_budget_usd": cfg.daily_risk_budget_usd, "contracts_cap": cfg.contracts_cap,
        "trailing_dd_limit_usd": cfg.trailing_dd_limit_usd, "profit_target_usd": cfg.profit_target_usd,
    }


@app.get("/api/executor/accounts/{account_id}/cme-config")
async def api_executor_get_cme_config(account_id: int, request: Request, db: Session = Depends(get_db)):
    """Read counterpart to the POST route below -- same ownership check and
    same no-side-effect-on-read convention as the Alt Matrix config GET
    route above."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    cfg = db.query(_CMEConfig).filter_by(account_id=account_id).first()
    return JSONResponse({"ok": True, "config": _cme_config_dict(cfg, account_id)})


@app.post("/api/executor/accounts/{account_id}/cme-config")
async def api_executor_set_cme_config(account_id: int, request: Request, body: CMEConfigRequest, db: Session = Depends(get_db)):
    """CME's own per-account enable/sizing/drawdown config, mirroring the
    Alt Matrix config route's lazy-init-on-write idiom exactly."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    cfg = db.query(_CMEConfig).filter_by(account_id=account_id).first()
    if cfg is None:
        cfg = _CMEConfig(account_id=account_id)
        db.add(cfg)
        db.flush()
    for field in ("mnq_enabled", "mes_enabled", "daily_risk_budget_usd", "contracts_cap", "trailing_dd_limit_usd", "profit_target_usd"):
        value = getattr(body, field)
        if value is not None:
            setattr(cfg, field, value)
    db.commit()
    return JSONResponse({"ok": True, "config": _cme_config_dict(cfg, account_id)})


@app.post("/api/tradovate/flatten_all")
async def api_tradovate_flatten_all(account_id: int, request: Request, db: Session = Depends(get_db)):
    """Fleet Emergency Flatten -- NEW functionality, no analog anywhere
    else in this codebase (the existing per-account/global kill switch only
    ever blocks NEW orders, never touches an existing position -- see
    cme_executor.py::emergency_flatten()'s own header). Same ownership-
    based auth as every other account mutation route -- deliberately NOT
    a fleet-wide admin action from this one route (CC_INTERFACE §8E's own
    'Fleet' framing is about the dashboard button covering every account
    the logged-in user can see; each account's flatten is still scoped to
    that one account, same mutual-isolation rule as everything else on the
    executor domain)."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    import cme_executor
    try:
        result = await cme_executor.emergency_flatten(db, account)
        db.commit()
        return JSONResponse({"ok": True, **result})
    except Exception as e:
        db.rollback()
        print(f"[CME] emergency flatten failed for account {account_id}: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/cme/orders/{order_id}/cancel")
async def api_cme_cancel_order(order_id: int, request: Request, db: Session = Depends(get_db)):
    """Desk-page build (2026-11-xx) -- promotes the real cancel/close call
    (previously only reachable via the admin test-order tool,
    /api/admin/cme-order-placement-test/{account_id}/cancel) into a real,
    single-order route a human can hit from cme_desk.html. Same owner-or-
    admin gate as every other account-mutation route on this domain."""
    from database import CMEOrder as _CMEOrder
    ctx = get_user_context(request, db)
    order = db.query(_CMEOrder).filter_by(id=order_id).first()
    if order is None:
        return JSONResponse({"ok": False, "error": "No such order."}, status_code=404)
    account = db.query(_ExecutorAccount).filter_by(id=order.account_id).first()
    if account is None or not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    import cme_executor
    try:
        result = await cme_executor.cancel_or_close_order(db, account, order, exit_reason="MANUAL")
        db.commit()
        return JSONResponse({"ok": True, **result})
    except ValueError as e:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        db.rollback()
        print(f"[CME] cancel/close failed for order {order_id}: {e}")
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


_TRAVELER_OPEN_POSITION_STATES = ("ENTRY_FILLED_UNPROTECTED", "ENTRY_FILLED_ORDERS_PLACED")


@app.post("/api/executor/orders/{order_id}/cancel")
async def api_executor_cancel_traveler_order(order_id: int, request: Request, db: Session = Depends(get_db)):
    """Desk-page build (2026-11-xx) -- the Traveler desk has had a real
    kill switch since day one but no way to act on ONE specific order; this
    is that. Branches on management_state: a still-resting entry gets
    cancel_traveler_entry_order() (generalized from the automated expiry-
    only _cancel_expired_traveler_entry_order(), executor_live_e1_engine.py),
    an already-filled open position gets _market_close_traveler_order().
    Same owner-or-admin gate as the kill-switch/flatten routes."""
    import executor_live_e1_engine as _e1
    from database import TravelerPlan as _TravelerPlan
    ctx = get_user_context(request, db)
    order = db.query(_ExecutorOrder).filter_by(id=order_id).first()
    if order is None:
        return JSONResponse({"ok": False, "error": "No such order."}, status_code=404)
    account = db.query(_ExecutorAccount).filter_by(id=order.account_id).first()
    if account is None or not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    traveler_plan = db.query(_TravelerPlan).filter_by(id=order.traveler_plan_id).first()
    if traveler_plan is None:
        return JSONResponse({"ok": False, "error": "No parent traveler plan found for this order."}, status_code=404)

    try:
        client = _e1._client_for(account)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    symbol = order.symbol.replace("/", "")

    if order.management_state == "PENDING_ENTRY" and order.entry_exchange_order_id and not order.entry_fill_price:
        try:
            await _e1.cancel_traveler_entry_order(db, account, client, symbol, traveler_plan, order, close_reason="MANUAL")
            db.commit()
            return JSONResponse({"ok": True, "action": "cancelled"})
        except Exception as e:
            db.rollback()
            return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    elif order.management_state in _TRAVELER_OPEN_POSITION_STATES:
        before_state = order.management_state
        try:
            await _e1._market_close_traveler_order(
                db, account, client, symbol, traveler_plan, order,
                exit_reason="MANUAL", c5_fired=False, bbwp_fired=False,
            )
        except Exception as e:
            db.rollback()
            return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
        if order.management_state == before_state:
            # _market_close_traveler_order() never raises on failure -- it
            # just leaves the row untouched and writes an audit row (never
            # assume closed on a call that didn't actually confirm).
            db.rollback()
            return JSONResponse({"ok": False, "error": "Close did not confirm -- check the exchange directly, try again shortly."}, status_code=502)
        db.commit()
        return JSONResponse({"ok": True, "action": "closed"})
    else:
        return JSONResponse({"ok": False, "error": f"order {order_id} is not in a cancellable/closeable state ({order.management_state!r})."}, status_code=400)


_ALT_MATRIX_CLOSEABLE_STATES = ("ENTRY_FILLED_UNPROTECTED", "FILLED", "TRAILING")


@app.post("/api/alt-matrix/orders/{order_id}/cancel")
async def api_alt_matrix_cancel_order(order_id: int, request: Request, db: Session = Depends(get_db)):
    """Desk-page build (2026-11-xx) -- no cancel/close entry point existed
    for Alt Matrix at all before this (confirmed via grep). Alt Matrix
    entries are immediate MARKET orders (alt_matrix_executor.py, order_type
    == "MARKET"), not resting limits like Traveler/CME -- there is no real
    pre-fill order to cancel, so this is really "close the open position,"
    reusing alt_matrix_executor.market_close() directly. A PENDING_ENTRY
    row (the market order is still being placed, a sub-second window) 400s
    rather than attempting anything against a row with no resting order on
    the exchange to act on."""
    from database import AltMatrixOrder as _AltMatrixOrder
    import alt_matrix_executor
    ctx = get_user_context(request, db)
    order = db.query(_AltMatrixOrder).filter_by(id=order_id).first()
    if order is None:
        return JSONResponse({"ok": False, "error": "No such order."}, status_code=404)
    account = db.query(_ExecutorAccount).filter_by(id=order.account_id).first()
    if account is None or not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    if order.management_state == "PENDING_ENTRY":
        return JSONResponse({"ok": False, "error": "Order is still being placed (market order, sub-second window) -- try again in a moment."}, status_code=400)
    if order.management_state not in _ALT_MATRIX_CLOSEABLE_STATES:
        return JSONResponse({"ok": False, "error": f"order {order_id} is not in a closeable state ({order.management_state!r})."}, status_code=400)

    before_state = order.management_state
    try:
        await alt_matrix_executor.market_close(db, account, order, exit_reason="MANUAL")
    except Exception as e:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    if order.management_state == before_state:
        # market_close() never raises on failure -- it leaves the row
        # untouched and writes an audit row (never assume closed on a call
        # that didn't actually confirm).
        db.rollback()
        return JSONResponse({"ok": False, "error": "Close did not confirm -- check the exchange directly, try again shortly."}, status_code=502)
    db.commit()
    return JSONResponse({"ok": True, "action": "closed"})


@app.get("/api/dashboard/account-balance-history")
async def api_dashboard_account_balance_history(account_id: int, request: Request, days: int = 30, db: Session = Depends(get_db)):
    """Desk-page reporting build (2026-11-xx) -- reads
    ExecutorAccountBalanceSnapshot, populated by account_balance_snapshot.
    run_balance_snapshot_loop()'s background task. Same owner-or-admin gate
    as every other single-account route on this domain (kill-switch,
    flatten, config) -- not the multi-account-scoped pattern /api/dashboard/
    overview uses, since this always names one specific account."""
    from database import ExecutorAccountBalanceSnapshot as _BalanceSnapshot
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    since = datetime.utcnow() - timedelta(days=days)
    rows = (
        db.query(_BalanceSnapshot)
        .filter(_BalanceSnapshot.account_id == account_id, _BalanceSnapshot.captured_at >= since)
        .order_by(_BalanceSnapshot.captured_at.asc())
        .all()
    )
    return JSONResponse({
        "ok": True,
        "account_id": account_id,
        "days": days,
        "snapshots": [
            {
                "captured_at": r.captured_at.isoformat() if r.captured_at else None,
                "balance_usd": r.balance_usd,
                "equity_usd": r.equity_usd,
                "source": r.source,
            }
            for r in rows
        ],
    })


@app.post("/api/executor/accounts/{account_id}/assumed-balance")
async def api_executor_set_assumed_balance(account_id: int, request: Request, body: ExecutorAssumedBalanceRequest, db: Session = Depends(get_db)):
    """CC_WORK_ORDER_ASSUMED_BALANCE.md (2026-09-16) -- the fallback balance
    source executor_plan_builder.py uses for an account with no
    credentials (every DRY_RUN evaluation account) or a failed live
    balance query. Was display-only before this route existed -- direct DB
    edits would violate the audited-action bar every other account
    mutation in this file follows."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    try:
        _executor_accounts.set_assumed_balance(db, account, body.assumed_balance_usd, by=ctx.get("email") or "unknown")
    except ValueError as e:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


@app.post("/api/executor/accounts/{account_id}/tradovate-account-info")
async def api_executor_set_tradovate_account_info(account_id: int, request: Request, body: TradovateAccountInfoRequest, db: Session = Depends(get_db)):
    """Sets the real Tradovate accountId cme_tradovate_client.py's
    get_balance()/get_positions() filter on. Without this, VERIFY AUTH's
    balance check silently targets accountId=0 -- looks like a clean
    "zero balance" pass, not the real error it should be."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    account.tradovate_account_id = body.tradovate_account_id
    if body.tradovate_account_name is not None:
        account.tradovate_account_name = body.tradovate_account_name
    if body.tradovate_is_demo is not None:
        account.tradovate_is_demo = body.tradovate_is_demo
    if body.execution_provider is not None:
        provider = body.execution_provider.strip().lower()
        if provider not in ("tradovate", "crosstrade", ""):
            return JSONResponse({"ok": False, "error": "execution_provider must be 'tradovate' or 'crosstrade'."}, status_code=400)
        account.execution_provider = provider or None
    if body.crosstrade_account_id is not None:
        account.crosstrade_account_id = body.crosstrade_account_id.strip() or None
    _executor_accounts.write_audit(
        db, "ACCOUNT_UPDATED",
        f"Tradovate account info set for account {account.id}: id={body.tradovate_account_id}",
        account_id=account.id, actor=ctx.get("email") or "unknown",
        detail={
            "tradovate_account_id": body.tradovate_account_id,
            "tradovate_account_name": body.tradovate_account_name,
            "tradovate_is_demo": body.tradovate_is_demo,
            "execution_provider": body.execution_provider,
            "crosstrade_account_id": body.crosstrade_account_id,
        },
    )
    db.commit()
    return JSONResponse({"ok": True, "account": _serialize_account(account, db)})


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


@app.get("/api/executor/accounts/{account_id}/risk-state")
async def api_executor_get_risk_state(account_id: int, request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    state = _executor_accounts.get_or_init_risk_state(db, account)
    db.commit()
    return JSONResponse({"ok": True, "risk_state": {
        "risk_last_usd": state.risk_last_usd, "risk_floor_usd": state.risk_floor_usd,
        "risk_cap_usd": state.risk_cap_usd, "compounding_factor": state.compounding_factor,
        "last_trade_pnl_usd": state.last_trade_pnl_usd,
    }})


@app.post("/api/executor/accounts/{account_id}/risk-state")
async def api_executor_update_risk_state(account_id: int, request: Request, body: ExecutorRiskStateUpdateRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    changes = {field: getattr(body, field) for field in
               ("risk_last_usd", "risk_floor_usd", "risk_cap_usd", "compounding_factor")
               if getattr(body, field) is not None}
    state = _executor_accounts.update_risk_state(db, account, changes, updated_by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True, "risk_state": {
        "risk_last_usd": state.risk_last_usd, "risk_floor_usd": state.risk_floor_usd,
        "risk_cap_usd": state.risk_cap_usd, "compounding_factor": state.compounding_factor,
    }})


def _serialize_sizing_policy(policy: "_ExecutorSizingPolicy") -> Dict[str, Any]:
    return {
        "preset_name": policy.preset_name,
        "base_risk_usd": policy.base_risk_usd, "base_risk_pct": policy.base_risk_pct,
        "roll_in_pct": policy.roll_in_pct,
        "cap_abs_usd": policy.cap_abs_usd, "cap_pct": policy.cap_pct,
        "tier_threshold_usd": policy.tier_threshold_usd, "tier_flat_usd": policy.tier_flat_usd,
        "band_step_usd": policy.band_step_usd, "band_risk_per_step_usd": policy.band_risk_per_step_usd,
        "band_below_pct": policy.band_below_pct, "band_max_risk_usd": policy.band_max_risk_usd,
        "derisk_n": policy.derisk_n, "derisk_factor": policy.derisk_factor,
    }


@app.get("/api/executor/accounts/{account_id}/sizing-policy")
async def api_executor_get_sizing_policy(account_id: int, request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    policy = _executor_accounts.get_or_init_sizing_policy(db, account)
    db.commit()
    return JSONResponse({"ok": True, "sizing_policy": _serialize_sizing_policy(policy)})


@app.post("/api/executor/accounts/{account_id}/sizing-policy")
async def api_executor_update_sizing_policy(account_id: int, request: Request, body: ExecutorSizingPolicyUpdateRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    changes = body.model_dump(exclude_unset=True)
    try:
        policy = _executor_accounts.update_sizing_policy(db, account, changes, updated_by=ctx.get("email") or "unknown")
    except ValueError as e:
        db.rollback()
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    db.commit()
    return JSONResponse({"ok": True, "sizing_policy": _serialize_sizing_policy(policy)})


@app.post("/api/executor/accounts/{account_id}/sizing-policy/preview")
async def api_executor_preview_sizing_policy(account_id: int, request: Request, body: ExecutorSizingPolicyUpdateRequest, db: Session = Depends(get_db)):
    """NEVER persists -- computes what compute_stake() would return for
    the candidate policy (existing row overlaid with this request's
    explicitly-set fields, same merge semantics as the real update route)
    under three scenarios: the account's CURRENT state, and what it would
    look like immediately after a +2R win or a -1R loss got rolled in.
    Server-side only, same compute_stake() the real sizing call site
    uses -- this codebase's own precedent (verify-auth, the liquidation
    check, MMR tiers) never duplicates math into JS."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)

    policy = _executor_accounts.get_or_init_sizing_policy(db, account)
    changes = body.model_dump(exclude_unset=True)
    merged = {
        "base_risk_usd": policy.base_risk_usd, "base_risk_pct": policy.base_risk_pct,
        "roll_in_pct": policy.roll_in_pct, "cap_abs_usd": policy.cap_abs_usd, "cap_pct": policy.cap_pct,
        "tier_threshold_usd": policy.tier_threshold_usd, "tier_flat_usd": policy.tier_flat_usd,
        "band_step_usd": policy.band_step_usd, "band_risk_per_step_usd": policy.band_risk_per_step_usd,
        "band_below_pct": policy.band_below_pct, "band_max_risk_usd": policy.band_max_risk_usd,
        "derisk_n": policy.derisk_n, "derisk_factor": policy.derisk_factor,
    }
    merged.update(changes)
    # Same "setting only one of base_risk_usd/base_risk_pct clears the
    # other" rule update_sizing_policy() applies -- see that function's
    # own comment for why the "both explicitly set" case is left alone.
    switching_base = ("base_risk_usd" in changes) != ("base_risk_pct" in changes)
    if switching_base:
        if changes.get("base_risk_usd") is not None:
            merged["base_risk_pct"] = None
        elif changes.get("base_risk_pct") is not None:
            merged["base_risk_usd"] = None
    # Same "switching TO banded clears the base + tier + standalone caps"
    # rule as update_sizing_policy() -- so the preview matches what saving
    # produces (banded_risk carries its own band_max_risk_usd ceiling).
    if changes.get("band_step_usd") is not None:
        for _f in ("base_risk_usd", "base_risk_pct", "tier_threshold_usd",
                   "tier_flat_usd", "cap_abs_usd", "cap_pct"):
            if _f not in changes:
                merged[_f] = None
    try:
        _executor_accounts._validate_sizing_policy(merged)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    risk_state = _executor_accounts.get_or_init_risk_state(db, account)
    db.commit()

    balance_usd: Optional[float] = None
    balance_source = "not queried -- policy does not use account balance"
    if (merged["base_risk_pct"] is not None or merged["cap_pct"] is not None
            or merged["tier_threshold_usd"] is not None or merged["band_step_usd"] is not None):
        balance_state = await _executor_plan_builder._query_real_balance(account)
        balance_usd = balance_state["balance_usd"]
        balance_source = balance_state["source"]

    # 2026-09-07: mirrors update_sizing_policy()'s own fix -- if this
    # preview is for a NEW base_risk_usd (different from what's already
    # saved), "Current" must show what saving would actually produce
    # (risk_last_usd reset to the new base), not the stale saved value.
    # Never persisted here (this route never commits the reset) -- purely
    # what the number WOULD be.
    new_base_risk_usd = changes.get("base_risk_usd")
    effective_risk_last_usd = (
        new_base_risk_usd if (new_base_risk_usd is not None and new_base_risk_usd != policy.base_risk_usd)
        else risk_state.risk_last_usd
    )

    def _stake(risk_last_usd: float, consecutive_losses: int) -> Dict[str, Any]:
        stake, detail = _executor_sizing.compute_stake(
            risk_last_usd=risk_last_usd, base_risk_pct=merged["base_risk_pct"], account_balance_usd=balance_usd,
            tier_threshold_usd=merged["tier_threshold_usd"], tier_flat_usd=merged["tier_flat_usd"],
            band_step_usd=merged["band_step_usd"], band_risk_per_step_usd=merged["band_risk_per_step_usd"],
            band_below_pct=merged["band_below_pct"], band_max_risk_usd=merged["band_max_risk_usd"],
            cap_abs_usd=merged["cap_abs_usd"], cap_pct=merged["cap_pct"],
            consecutive_losses=consecutive_losses, derisk_n=merged["derisk_n"], derisk_factor=merged["derisk_factor"],
        )
        return {**detail, "stake_usd": stake, "balance_source": balance_source}

    try:
        current = _stake(effective_risk_last_usd, risk_state.consecutive_losses)

        # +2R win: pnl = 2x the CURRENT stake, rolled in via compute_next_risk
        # when roll_in_pct is set; a win always resets the loss streak.
        win_pnl = 2.0 * current["stake_usd"]
        risk_last_after_win = effective_risk_last_usd
        if merged["roll_in_pct"] is not None:
            risk_last_after_win = _executor_sizing.compute_next_risk(
                risk_last=effective_risk_last_usd, last_trade_pnl=win_pnl,
                floor=risk_state.risk_floor_usd, cap=merged["cap_abs_usd"] or risk_state.risk_cap_usd,
                factor=merged["roll_in_pct"],
            )
        after_2r_win = _stake(risk_last_after_win, 0)

        # -1R loss: pnl = -1x the CURRENT stake, rolled in the same way;
        # a loss always increments the streak.
        loss_pnl = -1.0 * current["stake_usd"]
        risk_last_after_loss = effective_risk_last_usd
        if merged["roll_in_pct"] is not None:
            risk_last_after_loss = _executor_sizing.compute_next_risk(
                risk_last=effective_risk_last_usd, last_trade_pnl=loss_pnl,
                floor=risk_state.risk_floor_usd, cap=merged["cap_abs_usd"] or risk_state.risk_cap_usd,
                factor=merged["roll_in_pct"],
            )
        after_1r_loss = _stake(risk_last_after_loss, risk_state.consecutive_losses + 1)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": f"preview calculation failed: {e}"}, status_code=400)

    return JSONResponse({"ok": True, "preview": {
        "current": current, "after_2r_win": after_2r_win, "after_1r_loss": after_1r_loss,
        # 2026-09-07, SIZING_AND_ISOLATION.md Part 1 -- the wizard's "current
        # balance shown at top" requirement needs the actual number, not
        # just the human-readable balance_source string each _stake() dict
        # already carries.
        "balance_usd": balance_usd,
    }})


@app.post("/api/executor/accounts/{account_id}/record-trade-result")
async def api_executor_record_trade_result(account_id: int, request: Request, body: ExecutorTradeResultRequest, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None:
        return JSONResponse({"ok": False, "error": "No such account."}, status_code=404)
    if not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    state = _executor_accounts.record_trade_result(
        db, account, pnl_usd=body.pnl_usd, trade_plan_id=body.trade_plan_id, recorded_by=ctx.get("email") or "unknown")
    db.commit()
    return JSONResponse({"ok": True, "risk_state": {
        "risk_last_usd": state.risk_last_usd, "consecutive_losses": state.consecutive_losses,
        "last_trade_pnl_usd": state.last_trade_pnl_usd,
    }})


@app.get("/api/executor/orders")
async def api_executor_list_orders(request: Request, db: Session = Depends(get_db), account_id: Optional[int] = None, limit: int = 100):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Login required."}, status_code=403)
    q = db.query(_ExecutorOrder)
    if account_id is not None:
        account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
        if account is None or not _executor_owner_or_admin(ctx, account):
            return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
        q = q.filter(_ExecutorOrder.account_id == account_id)
    else:
        # No admin bypass here either (2026-09-05, same reasoning as
        # api_executor_list_accounts) -- without an explicit account_id,
        # this always scopes to the logged-in user's own accounts.
        owned_ids = [a.id for a in db.query(_ExecutorAccount).filter_by(user_id=ctx["user"].id).all()]
        q = q.filter(_ExecutorOrder.account_id.in_(owned_ids)) if owned_ids else q.filter(_ExecutorOrder.id.is_(None))
    orders = q.order_by(_ExecutorOrder.id.desc()).limit(min(limit, 500)).all()
    return JSONResponse({"ok": True, "orders": [{
        "id": o.id, "trade_plan_id": o.trade_plan_id, "account_id": o.account_id, "mode": o.mode,
        "symbol": o.symbol, "direction": o.direction, "entry_price": o.entry_price, "stop_price": o.stop_price,
        "t1_price": o.t1_price, "t2_price": o.t2_price, "t3_price": o.t3_price,
        "risk_dollars_used": o.risk_dollars_used, "qty": o.qty, "leverage_used": o.leverage_used,
        "margin_required_usd": o.margin_required_usd, "liquidation_price_estimate": o.liquidation_price_estimate,
        "liquidation_check_passed": o.liquidation_check_passed, "decision": o.decision,
        "decision_reason": o.decision_reason, "created_at": o.created_at.isoformat() if o.created_at else None,
        # 2026-09-07, Domain 2 (executor_live_engine.py) -- real managed-
        # trade fields, populated only for mode=LIVE rows that actually
        # placed a real order. Read-only here; this system runs itself,
        # no admin override controls beyond the existing kill switches.
        "tier": o.tier, "management_state": o.management_state, "position_id": o.position_id,
        "entry_status": o.entry_status, "entry_fill_price": o.entry_fill_price,
        "t1_status": o.t1_status, "t1_fill_price": o.t1_fill_price, "t1_leg_r": o.t1_leg_r,
        "t3_status": o.t3_status, "t3_fill_price": o.t3_fill_price, "runner_r": o.runner_r,
        "sl_price_current": o.sl_price_current, "sl_moved_to_be_at": o.sl_moved_to_be_at.isoformat() if o.sl_moved_to_be_at else None,
        "realized_pnl_r": o.realized_pnl_r, "close_reason": o.close_reason,
        "closed_at": o.closed_at.isoformat() if o.closed_at else None,
    } for o in orders]})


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


# _serialize_mechanism_test() removed 2026-09-23 (V2 Crown retirement,
# Andy's ruling: retire executor_mechanism_test.py alongside V2 -- its
# SPLIT/V2-flavored order shape, concurrent T1+T3 limits + BE-move, has no
# Traveler/E1 analog and was never decision-path-coupled). See the tiny-
# test route block's own removal comment further down for the full list.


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


# executor_mechanism_test.py and its 10 tiny-test routes (place,
# partial-close, move-sl-breakeven, flash-close, place/check/cancel-
# resting-t1-limit, place/check/cancel-concurrent-t1-t3-limits, list,
# detail) removed 2026-09-23 (V2 Crown retirement, Andy's explicit
# ruling: retire alongside V2) -- a standalone, real-money manual
# diagnostic never wired into either automated engine, with SPLIT/V2-
# flavored order-shape logic (concurrent T1+T3 limits, breakeven move)
# that has no Traveler/MGMT_E1_STACK analog. `ExecutorMechanismTest` rows
# already written stay in the DB per the "leave the table" convention --
# only the code that could create new ones is gone. The shared live-
# orders global gate below (persistent flag + confirm phrase) is
# untouched -- it's not tiny-test-specific infrastructure.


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


@app.get("/traveler-desk")
async def page_traveler_desk(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return RedirectResponse("/login", status_code=303)
    return _template_or_fallback(request, templates, "traveler_desk.html", ctx)


@app.get("/cme-desk")
async def page_cme_desk(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return RedirectResponse("/login", status_code=303)
    return _template_or_fallback(request, templates, "cme_desk.html", ctx)


@app.get("/alt-matrix-desk")
async def page_alt_matrix_desk(request: Request, db: Session = Depends(get_db)):
    # No login redirect -- the page itself degrades correctly for
    # anonymous viewers (public snapshot only), same precedent as
    # Market Radar's own public page.
    ctx = get_user_context(request, db)
    return _template_or_fallback(request, templates, "alt_matrix_desk.html", ctx)


# ==============================================================================
# SIGNAL PERFORMANCE TRACKER — API ENDPOINT
# ==============================================================================

class SignalLogRequest(BaseModel):
    """Validated request body for POST /api/signal/log."""
    source: Literal["meta_signals", "kabroda_radar"]    # validated at parse time
    symbol: str                                         # "BTC/USDT" (will be normalized)
    direction: Literal["LONG", "SHORT"]                 # validated at parse time
    entry_price: Optional[float] = None
    stop_price: Optional[float] = None
    tp1_price: Optional[float] = None
    tp2_price: Optional[float] = None
    tp3_price: Optional[float] = None
    signal_timeframe: Optional[str] = None               # "15M" | "1H" | "4H" | etc.
    price_action_regime: Optional[str] = None            # TRENDING | RANGING | COMPRESSING | EXPANDING
    indicator_snapshot: Optional[dict] = None            # Full multi-TF indicator state
    confluence_score: Optional[int] = None
    dominant_direction: Optional[str] = None
    conviction: Optional[str] = None
    jewel_gate_open: Optional[bool] = None
    jewel_direction: Optional[str] = None
    jewel_conviction: Optional[str] = None
    jewel_summary: Optional[str] = None
    nearest_support: Optional[float] = None
    nearest_resistance: Optional[float] = None
    kabroda_read: Optional[str] = None
    signal_timestamp: str                               # ISO 8601 datetime string


@app.post("/api/signal/log")
async def log_signal_performance(
    body: SignalLogRequest,
    request: Request,
    db: Session = Depends(get_db)
):
    """Log a full signal performance snapshot to the database.

    Auth: X-API-Key header must match SIGNAL_API_KEY env variable.
    Idempotency: (source, symbol, direction, signal_timestamp) is unique.
    Symbol is normalized to BTC/USDT format on write.
    """
    # --- Auth ---
    api_key = request.headers.get("X-API-Key", "")
    expected_key = os.getenv("SIGNAL_API_KEY", "")
    if not expected_key or not hmac.compare_digest(api_key, expected_key):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    # --- Normalize symbol ---
    from market_data import _normalize_symbol
    norm_symbol = _normalize_symbol(body.symbol)

    # --- Parse timestamp ---
    try:
        ts = datetime.fromisoformat(body.signal_timestamp)
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid signal_timestamp (use ISO 8601)"}, status_code=400)

    # --- Idempotency check ---
    existing = db.query(SignalPerformanceLog).filter(
        SignalPerformanceLog.source == body.source,
        SignalPerformanceLog.symbol == norm_symbol,
        SignalPerformanceLog.direction == body.direction,
        SignalPerformanceLog.signal_timestamp == ts,
    ).first()
    if existing:
        return JSONResponse({"ok": True, "id": existing.id, "duplicate": True})

    # --- Build row ---
    row = SignalPerformanceLog(
        source=body.source,
        symbol=norm_symbol,
        direction=body.direction,
        entry_price=body.entry_price,
        stop_price=body.stop_price,
        tp1_price=body.tp1_price,
        tp2_price=body.tp2_price,
        tp3_price=body.tp3_price,
        signal_timeframe=body.signal_timeframe,
        price_action_regime=body.price_action_regime,
        indicator_snapshot=json.dumps(body.indicator_snapshot) if body.indicator_snapshot else None,
        confluence_score=body.confluence_score,
        dominant_direction=body.dominant_direction,
        conviction=body.conviction,
        jewel_gate_open=body.jewel_gate_open,
        jewel_direction=body.jewel_direction,
        jewel_conviction=body.jewel_conviction,
        jewel_summary=body.jewel_summary,
        nearest_support=body.nearest_support,
        nearest_resistance=body.nearest_resistance,
        kabroda_read=body.kabroda_read,
        signal_timestamp=ts,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    return JSONResponse({"ok": True, "id": row.id, "duplicate": False})


@app.get("/api/export/gate-log.csv")
async def export_gate_log_csv(request: Request, since: Optional[str] = None, symbol: Optional[str] = None, db: Session = Depends(get_db)):
    """KABRODA_COM_TRADE_PLAN_SPEC.md SS9a/SS9c -- the ONE site-side piece
    of the forward-test log division of labor (AGENT_LOG.md, DeepSeek/Andy,
    2026-08-31, Kabroda AI Brain repo commit c5487a6): kabroda.com RECORDS
    (writes GateLog -- locks, plans, transitions, everything the site
    knows, mechanical facts only); the Brain AUDITS (§9b drift check, §9c
    reconciliation, and fills the pressure/would_have_r columns on its own
    closure pass). This export is how the Brain pulls rows without
    touching site internals -- kabroda.com does not run any analytics on
    this data itself, by design.

    Auth: X-API-Key header must match GATE_LOG_EXPORT_API_KEY env var
    (same pattern as /api/signal/log's SIGNAL_API_KEY -- fails closed if
    the env var is unset).
    Params: since=YYYY-MM-DD (optional, date_key >= this -- for
    incremental pulls); symbol=BTC/USDT (optional filter).
    Every GateLog column is included, in declaration order -- this
    endpoint does not pick and choose; the Brain's own tooling decides
    what it needs from the full row, matching §9c's "the log is the
    source of truth, everything else is a view over it."
    """
    api_key = request.headers.get("X-API-Key", "")
    expected_key = os.getenv("GATE_LOG_EXPORT_API_KEY", "")
    if not expected_key or not hmac.compare_digest(api_key, expected_key):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    from database import GateLog as _GateLogExport
    query = db.query(_GateLogExport)
    if since:
        query = query.filter(_GateLogExport.date_key >= since)
    if symbol:
        query = query.filter(_GateLogExport.symbol == symbol)
    rows = query.order_by(_GateLogExport.date_key.asc(), _GateLogExport.id.asc()).all()

    columns = [c.name for c in _GateLogExport.__table__.columns]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([getattr(row, col) for col in columns])

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=gate_log_export.csv"},
    )


@app.get("/api/export/traveler-log.csv")
async def export_traveler_log_csv(request: Request, since: Optional[str] = None, symbol: Optional[str] = None, db: Session = Depends(get_db)):
    """The Traveler-native counterpart to /api/export/gate-log.csv above,
    built 2026-09-23 (V2 Crown retirement) -- GateLog becomes fully dead
    once decision_engine.py is gone (it's the ONLY thing that ever wrote
    it), and it was the Kabroda AI Brain's only forward-test pull
    mechanism. Andy's explicit ruling: ship this FIRST, before GateLog is
    actually deleted, so the Brain never loses its forward-test data
    source -- not an after-the-fact backfill.

    Auth: same pattern as gate-log.csv -- X-API-Key header must match
    GATE_LOG_EXPORT_API_KEY. Deliberately reuses that same env var rather
    than adding a new one: the name becomes a minor legacy misnomer once
    GateLog itself is gone, but that's a one-line comment, not worth an
    operational change (a new Render env var) during this transition.
    Params: since=YYYY-MM-DD (date_key >= this), symbol=BTC/USDT -- both
    optional, same as gate-log.csv.

    Shape: one flat row per TravelerPlan, every TravelerPlan column (in
    declaration order) plus mgmt_-prefixed columns from its linked
    ExecutorOrder -- TravelerPlan has no P&L/exit field of its own, that
    lifecycle lives entirely on ExecutorOrder (see traveler_radar.py's own
    module docstring for the same fact). Order selection prefers a
    LIVE-mode order over DRY_RUN per plan, resolved in one batch query
    (not one extra round-trip per row) -- the same rule
    /api/admin/traveler-plan-status and /api/dashboard/mas-history already
    use, never a blind "last inserted" pick.
    """
    api_key = request.headers.get("X-API-Key", "")
    expected_key = os.getenv("GATE_LOG_EXPORT_API_KEY", "")
    if not expected_key or not hmac.compare_digest(api_key, expected_key):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    from database import TravelerPlan as _TravelerPlanExport
    query = db.query(_TravelerPlanExport)
    if since:
        query = query.filter(_TravelerPlanExport.date_key >= since)
    if symbol:
        query = query.filter(_TravelerPlanExport.symbol == symbol)
    plans = query.order_by(_TravelerPlanExport.date_key.asc(), _TravelerPlanExport.id.asc()).all()

    plan_ids = [p.id for p in plans]
    # 2026-10-06 (R1 re-arm): keyed by (plan_id, is_rearm) now, not plan_id
    # alone -- REAL bug fix, not just an extension. Before this, a re-arm
    # order's always-higher id would win the LIVE-preference tie-break the
    # moment one existed (both "LIVE", neither check looked at is_rearm),
    # silently replacing the PRIMARY order's own row in this export with
    # the re-arm's -- exactly the gap LIVE_BEHAVIOR_BASELINE.md's own "30/
    # 90-day monitoring... separates re-arm stream outcomes from primary"
    # requirement cannot tolerate.
    order_by_plan = {}
    for o in db.query(_ExecutorOrder).filter(
        _ExecutorOrder.traveler_plan_id.in_(plan_ids)
    ).order_by(_ExecutorOrder.id.desc()).all():
        key = (o.traveler_plan_id, o.is_rearm)
        existing = order_by_plan.get(key)
        if existing is None or (o.mode == "LIVE" and existing.mode != "LIVE"):
            order_by_plan[key] = o

    plan_columns = [c.name for c in _TravelerPlanExport.__table__.columns]
    mgmt_columns = ["mgmt_mode", "mgmt_management_state", "mgmt_entry_fill_price",
                     "mgmt_entry_fill_time", "mgmt_exit_reason", "mgmt_exit_price",
                     "mgmt_exit_time", "mgmt_realized_pnl_r", "mgmt_c5_fired", "mgmt_bbwp_fired"]
    rearm_mgmt_columns = ["rearm_mgmt_mode", "rearm_mgmt_management_state", "rearm_mgmt_entry_fill_price",
                           "rearm_mgmt_entry_fill_time", "rearm_mgmt_exit_reason", "rearm_mgmt_exit_price",
                           "rearm_mgmt_exit_time", "rearm_mgmt_realized_pnl_r", "rearm_mgmt_c5_fired", "rearm_mgmt_bbwp_fired"]
    columns = plan_columns + mgmt_columns + rearm_mgmt_columns

    def _order_fields(order):
        if order is None:
            return [None] * 10
        return [order.mode, order.management_state, order.entry_fill_price,
                order.entry_fill_time, order.exit_reason, order.exit_price,
                order.exit_time, order.realized_pnl_r, order.c5_fired, order.bbwp_fired]

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for plan in plans:
        row = [getattr(plan, col) for col in plan_columns]
        row += _order_fields(order_by_plan.get((plan.id, False)))
        row += _order_fields(order_by_plan.get((plan.id, True)))
        writer.writerow(row)

    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=traveler_log_export.csv"},
    )


# ------------------------------------------------------------------
# Desk-page build (2026-11-xx): in-app "Download CSV" buttons for a
# logged-in user's own account, one per desk. Reuses the generation shape
# above (csv.writer/io.StringIO/Response, every column in declaration
# order) verbatim -- but NOT the X-API-Key auth above, which is a flat
# machine-to-machine secret, the wrong gate for a button a logged-in human
# clicks. Uses _executor_owner_or_admin() instead, the same "admin OR
# account owner" (in practice: full mutual isolation, see that function's
# own comment) gate every other account-mutation/detail route on this
# domain already uses. traveler-trades.csv is deliberately a NEW, separate
# route from /api/export/traveler-log.csv above -- that one stays exactly
# as-is (it's the Brain-facing, API-key-gated, TravelerPlan-based export).
# ------------------------------------------------------------------

def _csv_response(columns: list, rows: list, filename: str) -> Response:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([getattr(row, col) for col in columns])
    return Response(content=buf.getvalue(), media_type="text/csv",
                     headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.get("/api/export/cme-trades.csv")
async def export_cme_trades_csv(request: Request, account_id: int, since: Optional[str] = None, db: Session = Depends(get_db)):
    from database import CMEOrder as _CMEOrder
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None or not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    query = db.query(_CMEOrder).filter(_CMEOrder.account_id == account_id)
    if since:
        query = query.filter(_CMEOrder.closed_at >= since)
    rows = query.order_by(_CMEOrder.id.asc()).all()
    columns = [c.name for c in _CMEOrder.__table__.columns]
    return _csv_response(columns, rows, "cme_trades_export.csv")


@app.get("/api/export/alt-matrix-trades.csv")
async def export_alt_matrix_trades_csv(request: Request, account_id: int, since: Optional[str] = None, db: Session = Depends(get_db)):
    from database import AltMatrixOrder as _AltMatrixOrder
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None or not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    query = db.query(_AltMatrixOrder).filter(_AltMatrixOrder.account_id == account_id)
    if since:
        query = query.filter(_AltMatrixOrder.closed_at >= since)
    rows = query.order_by(_AltMatrixOrder.id.asc()).all()
    columns = [c.name for c in _AltMatrixOrder.__table__.columns]
    return _csv_response(columns, rows, "alt_matrix_trades_export.csv")


@app.get("/api/export/traveler-trades.csv")
async def export_traveler_trades_csv(request: Request, account_id: int, since: Optional[str] = None, db: Session = Depends(get_db)):
    """A NEW, distinct route from /api/export/traveler-log.csv above --
    that one is the Brain-facing, API-key-gated, TravelerPlan-based export
    and stays exactly as-is. This is ExecutorOrder-sourced (the real per-
    account order rows, including realized_pnl_usd/entry_fee_usd this same
    build added), for a logged-in owner's own account."""
    ctx = get_user_context(request, db)
    account = db.query(_ExecutorAccount).filter_by(id=account_id).first()
    if account is None or not _executor_owner_or_admin(ctx, account):
        return JSONResponse({"ok": False, "error": "Not authorized."}, status_code=403)
    query = db.query(_ExecutorOrder).filter(
        _ExecutorOrder.account_id == account_id, _ExecutorOrder.traveler_plan_id.isnot(None),
    )
    if since:
        query = query.filter(_ExecutorOrder.closed_at >= since)
    rows = query.order_by(_ExecutorOrder.id.asc()).all()
    columns = [c.name for c in _ExecutorOrder.__table__.columns]
    return _csv_response(columns, rows, "traveler_trades_export.csv")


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


# /api/agents/test-call removed 2026-08-30 -- fired a real, paid
# agent_core._call_agent() invocation for no operational purpose (an old
# "Phase 1 infrastructure test" button). Andy's call: no LLM tied to
# Kabroda's cost path, period.
#
# /api/agents/cost removed 2026-09-24 -- its only caller was the dashboard's
# now-removed "Agent Cost Monitor" panel. agent_core.get_cost_summary()
# (AgentRunLog-sourced) had been reading permanently empty/frozen data
# since 2026-08-17 -- agent_core._call_agent(), AgentRunLog's only writer,
# has had zero live callers since the 6-agent CrewAI crew was retired
# that same day.


@app.get("/indicators")
async def indicators(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx["is_logged_in"]: return RedirectResponse(url="/login", status_code=303)
    return _template_or_fallback(request, templates, "indicators.html", ctx)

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
    if not ctx["is_admin"]: return RedirectResponse("/suite/dashboard")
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
    if not ctx.get("is_admin"): return RedirectResponse("/suite/dashboard")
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

@app.get("/admin/interpreter-log")
async def admin_interpreter_log(request: Request, db: Session = Depends(get_db)):
    """Read-only view of the last 10 sessions of interpreter_log rows (admin only).
    Groups by session_date, shows MTF → gravity → junior_analyst in order.
    Used for weekly JA quality audits and bias_model wiring review."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_admin"):
        return RedirectResponse("/suite/dashboard")

    rows = (
        db.query(InterpreterLog)
        .filter(InterpreterLog.symbol == "BTC/USDT")
        .order_by(InterpreterLog.session_date.desc(), InterpreterLog.created_at.asc())
        .limit(30)
        .all()
    )

    # Group by session_date, preserve date order (most-recent first)
    from collections import OrderedDict
    sessions: OrderedDict = OrderedDict()
    for r in rows:
        if r.session_date not in sessions:
            sessions[r.session_date] = []
        sessions[r.session_date].append(r)

    _INTERP_ORDER = ["mtf_interpreter", "gravity_interpreter", "junior_analyst"]
    _INTERP_LABEL = {
        "mtf_interpreter":   "MTF ENERGY",
        "gravity_interpreter": "GRAVITY STRUCTURE",
        "junior_analyst":    "JUNIOR ANALYST (RECONCILIATION)",
    }
    _INTERP_COLOR = {
        "mtf_interpreter":   "#38bdf8",
        "gravity_interpreter": "#a78bfa",
        "junior_analyst":    "#34d399",
    }

    def _render_session(date_key: str, interp_rows: list) -> str:
        by_name = {r.interpreter_name: r for r in interp_rows}
        blocks = []
        for name in _INTERP_ORDER:
            r = by_name.get(name)
            label = _INTERP_LABEL.get(name, name)
            color = _INTERP_COLOR.get(name, "#94a3b8")
            if r is None:
                blocks.append(f"""
                <div style="margin-bottom:18px;">
                  <div style="color:{color};font-weight:bold;font-size:11px;letter-spacing:1px;margin-bottom:4px;">{label}</div>
                  <div style="color:#64748b;font-style:italic;">— not logged this session —</div>
                </div>""")
                continue
            ok_badge = (
                '<span style="background:#166534;color:#86efac;padding:1px 7px;border-radius:4px;font-size:10px;font-weight:bold;">OK</span>'
                if r.ran_successfully else
                '<span style="background:#7f1d1d;color:#fca5a5;padding:1px 7px;border-radius:4px;font-size:10px;font-weight:bold;">FAIL-OPEN</span>'
            )
            ts = r.created_at.strftime("%H:%M:%S UTC") if r.created_at else "?"
            text = r.output_text or "<em style='color:#64748b;'>None — fail-opened, no output</em>"
            safe_text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;") if r.output_text else text
            blocks.append(f"""
            <div style="margin-bottom:22px;">
              <div style="display:flex;align-items:center;gap:10px;margin-bottom:6px;">
                <span style="color:{color};font-weight:bold;font-size:11px;letter-spacing:1px;">{label}</span>
                {ok_badge}
                <span style="color:#475569;font-size:10px;">{ts}</span>
              </div>
              <pre style="background:#020617;border:1px solid #1e293b;border-radius:6px;padding:14px;
                          font-family:'JetBrains Mono',monospace;font-size:12px;line-height:1.6;
                          color:#cbd5e1;white-space:pre-wrap;word-break:break-word;margin:0;">{safe_text}</pre>
            </div>""")
        return "".join(blocks)

    session_blocks = []
    for date_key, interp_rows in sessions.items():
        session_id = interp_rows[0].session_id if interp_rows else "?"
        inner = _render_session(date_key, interp_rows)
        session_blocks.append(f"""
        <div style="background:#0f172a;border:1px solid #1e293b;border-radius:10px;
                    padding:24px;margin-bottom:28px;">
          <div style="display:flex;align-items:baseline;gap:14px;margin-bottom:18px;
                      border-bottom:1px solid #1e293b;padding-bottom:12px;">
            <span style="color:#f1f5f9;font-weight:bold;font-size:16px;">{date_key}</span>
            <span style="color:#475569;font-size:11px;">{session_id}</span>
          </div>
          {inner}
        </div>""")

    body = "\n".join(session_blocks) if session_blocks else (
        "<p style='color:#64748b;'>No interpreter_log rows found for BTC/USDT. "
        "Table exists but may be empty — check that the JA has run at least one session.</p>"
    )

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Interpreter Log — Kabroda Admin</title>
  <style>
    body {{ background:#020617; color:#cbd5e1; font-family:'JetBrains Mono',monospace;
            margin:0; padding:32px; box-sizing:border-box; }}
    a {{ color:#38bdf8; text-decoration:none; }}
    a:hover {{ text-decoration:underline; }}
  </style>
</head>
<body>
  <div style="max-width:900px;margin:0 auto;">
    <div style="margin-bottom:28px;">
      <div style="color:#94a3b8;font-size:11px;letter-spacing:2px;margin-bottom:6px;">KABRODA ADMIN</div>
      <h1 style="color:#f1f5f9;font-size:22px;margin:0 0 6px;">INTERPRETER LOG</h1>
      <div style="color:#475569;font-size:12px;">
        BTC/USDT &nbsp;·&nbsp; last {len(sessions)} sessions &nbsp;·&nbsp;
        MTF → Gravity → Junior Analyst &nbsp;·&nbsp;
        <a href="/admin">← admin</a>
      </div>
    </div>
    {body}
  </div>
</body>
</html>"""
    return HTMLResponse(content=html)


# --- API EXECUTION ROUTES ---
@app.post("/api/dmr/run-raw")
async def dmr_run_raw(request: Request, db: Session = Depends(get_db)):
    # Retired alongside GET /suite (session_control.html) above -- this was
    # its only caller. Had called battlebox_pipeline.get_session_review(),
    # deleted 2026-05-03 (commit 755df1d) and never updated here, so this
    # route has 500'd with an AttributeError on every real call for 6
    # months already. Honest 410 now, matching the /api/lti/protocol
    # retirement pattern, instead of leaving a route that still crashes.
    uid = request.session.get(auth.SESSION_KEY)
    if not uid: raise HTTPException(status_code=401)
    return JSONResponse({"ok": False, "error": "Session Control / BattleBox has been retired."}, status_code=410)

# /api/dmr/live removed 2026-08-30 -- returned battlebox_pipeline.py's entire
# unfiltered get_live_battlebox() payload, but had zero frontend callers
# (grepped every template/JS, nothing fetches it) and zero test coverage.
# Andy's call: archive it.

# /api/radar/scan removed 2026-09-24 (V2 Crown retirement, Step 3f-i) --
# market_radar.py's own live-MTF-rescan endpoint, the "Phase 2" companion
# to the also-removed /api/radar/snapshot. The Traveler's own polling
# engine IS the live state (traveler_plan_engine.py), so there's no
# separate on-demand rescan concept for it -- GET /api/radar/traveler-
# snapshot (Step 1) reads that live state directly instead.

# /api/research/run removed 2026-08-30 -- see the /suite/research-lab
# removal note above.

# /api/simulator/run + market_simulator.py archived 2026-08-28 -- see the
# /admin/simulator removal note above.

# ==============================================================================
# EXECUTIVE DASHBOARD API ROUTES (Phase 6 — read-only DB queries)
# ==============================================================================

@app.get("/api/dashboard/overview")
async def api_dashboard_overview(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    """2026-09-23 rebuild (V2 Crown retirement, CLAUDE.md "Strategic
    Direction"): total_sessions/fill_rate/win_rate/net_r used to read
    CampaignLog (V2's own session-lock shadow simulation, itself being
    retired). Repointed to TravelerPlan/ExecutorOrder -- the current live
    system -- rather than kept pointed at a table about to stop being
    written. `approved_rate` is renamed `fill_rate`: the Traveler has no
    lock-time gate/verdict at all (gate_traveler.py's own header -- every
    plan starts WAITING_CROSS unconditionally), so "approved" has no
    Traveler meaning; "% of sessions that actually reached a real fill" is
    the honest equivalent. `executor_realized_pnl_r`/`executor_closed_trades`
    below are untouched -- already ExecutorOrder-sourced, already correct,
    kept as the separate "every real order, any lineage" figure."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        from sqlalchemy import func
        from database import TravelerPlan as _TravelerPlan

        # P0 fix (2026-11-04, confirmed bug flagged in AGENT_LOG 2026-11-01
        # 16:30 CT -- independently re-verified against this exact code
        # before fixing, not taken on the report's word): every
        # ExecutorOrder-sourced figure below used to sum across EVERY
        # account/user in the database with zero filtering, so any logged-
        # in user saw every other user's real money P&L mixed into their
        # own numbers. TravelerPlan's own session/fill-rate stats just
        # below are deliberately left UNSCOPED -- they describe the gate's
        # own shared activity (how many sessions armed/filled), not any
        # one user's money, same as the public radar shows the same gate
        # state to everyone. Admins still see the system-wide total (the
        # same "no bypass except is_admin" pattern used everywhere else on
        # the executor domain); a non-admin user with zero ExecutorAccount
        # rows correctly gets zero/empty numbers below, not an error.
        if ctx.get("is_admin"):
            user_account_ids = None
        else:
            user_account_ids = [
                a_id for (a_id,) in db.query(_ExecutorAccount.id).filter(
                    _ExecutorAccount.user_id == ctx["user"].id
                ).all()
            ]

        def _scope_to_user(query):
            return query if user_account_ids is None else query.filter(_ExecutorOrder.account_id.in_(user_account_ids))

        total = db.query(func.count(_TravelerPlan.id)).filter(
            _TravelerPlan.symbol == "BTC/USDT").scalar() or 0
        filled = db.query(func.count(_TravelerPlan.id)).filter(
            _TravelerPlan.symbol == "BTC/USDT", _TravelerPlan.status == "FILLED").scalar() or 0
        fill_rate = round(filled / total * 100, 1) if total > 0 else 0.0

        # Win rate / net R: TravelerPlan has no P&L field of its own -- the
        # post-fill lifecycle (exit_reason/realized_pnl_r) lives entirely on
        # the linked ExecutorOrder (see traveler_radar.py's own module
        # docstring for the same fact). Real sum of realized_pnl_r, not a
        # win/loss COUNT -- same "stops aren't a clean +-1R" reasoning
        # CLAUDE.md rule 5 already established for the retired CampaignLog
        # version of this KPI.
        # Desk-page build (2026-11-xx): an optional, REAL date-range filter
        # -- before this, there was no way to ask "how did we do over the
        # last 30 days," only "lifetime total." Omitting `days` reproduces
        # the exact prior behavior (no filter added), so no existing caller
        # changes behavior by not passing it.
        def _scope_to_window(query, column):
            if days is None:
                return query
            since = datetime.utcnow() - timedelta(days=days)
            return query.filter(column >= since)

        resolved_r = [r for (r,) in _scope_to_window(_scope_to_user(db.query(_ExecutorOrder.realized_pnl_r).filter(
            _ExecutorOrder.traveler_plan_id.isnot(None),
            _ExecutorOrder.realized_pnl_r.isnot(None),
        )), _ExecutorOrder.exit_time).all()]
        win_rate = round(sum(1 for r in resolved_r if r > 0) / len(resolved_r) * 100, 1) if resolved_r else 0.0
        net_r = round(sum(resolved_r), 4)

        # "No two disagreeing performance numbers visible anywhere" --
        # net_r above (Traveler-linked orders only, DRY_RUN+LIVE combined,
        # the evaluation harness's own running total) and this figure
        # (every real ExecutorOrder, any lineage) are shown separately,
        # never merged, same principle the pre-retirement CampaignLog/
        # executor split already established.
        executor_r_raw = _scope_to_window(_scope_to_user(db.query(func.sum(_ExecutorOrder.realized_pnl_r)).filter(
            _ExecutorOrder.realized_pnl_r.isnot(None),
        )), _ExecutorOrder.exit_time).scalar()
        executor_realized_pnl_r = round(float(executor_r_raw or 0.0), 4)
        executor_closed_trades = _scope_to_window(_scope_to_user(db.query(func.count(_ExecutorOrder.id)).filter(
            _ExecutorOrder.realized_pnl_r.isnot(None),
        )), _ExecutorOrder.exit_time).scalar() or 0
        # spend_7d/cache_hit_rate (AgentRunLog-sourced) removed 2026-09-24 --
        # AgentRunLog's only writer, agent_core._call_agent(), has had zero
        # live callers since the 6-agent CrewAI crew was retired 2026-08-17;
        # this had been showing permanently frozen/zero data ever since,
        # same dead-metric family as the removed Agent Cost dashboard cards.
        return JSONResponse({"ok": True, "total_sessions": total, "fill_rate": fill_rate,
            "win_rate": win_rate, "net_r": net_r,
            "executor_realized_pnl_r": executor_realized_pnl_r, "executor_closed_trades": executor_closed_trades})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# /api/dashboard/accuracy and /api/dashboard/costs removed 2026-09-24 --
# both had gone fully dead: `grade_accuracy` was already removed outright
# 2026-09-23 (see the git history of this comment's old location for that
# reasoning), which left /api/dashboard/accuracy computing only
# confluence_accuracy -- DecisionJournal-sourced, and DecisionJournal's
# only writer (_inject_decision_journal(), kabroda_mas_flow.py) was
# deleted in the V2 Crown retirement's own 3e sub-step, so that chart had
# been showing permanently frozen data since. /api/dashboard/costs read
# AgentRunLog, whose only writer (agent_core._call_agent()) has had zero
# live callers since the 6-agent CrewAI crew was retired 2026-08-17 --
# that chart had been showing $0.00 for over a month. Andy's call, live
# on the dashboard: pull dead metrics rather than leave them looking
# active. Confirmed via grep: neither route had a caller anywhere except
# templates/suite_dashboard.html, both removed from it in the same pass.


@app.get("/api/dashboard/mas-history")
async def api_dashboard_mas_history(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    """2026-09-23 rebuild (V2 Crown retirement): repointed from CampaignLog
    (mas_approval_status/entry_price/stop_loss/t1/realized_pnl) to
    TravelerPlan/ExecutorOrder. `approval_counts` -> `status_counts`: the
    Traveler has no APPROVED/REJECTED verdict, only its own 5-value status
    enum (WAITING_CROSS/TERCILE_SKIPPED/WAITING_TOUCH/FILLED/DONE, see
    gate_traveler.py). `trades` now carries direction/exit_reason instead
    of bias/mas_approval_status -- each row's mgmt detail comes from its
    linked ExecutorOrder, preferring a LIVE-mode order over DRY_RUN (same
    rule traveler_radar.py/the admin traveler-plan-status route already
    use), resolved in one query rather than one extra round-trip per row."""
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        from sqlalchemy import func
        from database import TravelerPlan as _TravelerPlan

        # P0 fix (2026-11-04) -- same bug, same scoping fix, same reasoning
        # as /api/dashboard/overview above: status_counts (TravelerPlan-
        # only) stays unscoped (shared gate activity, not money); every
        # ExecutorOrder-sourced figure below (pnl_series, each trade's own
        # realized_pnl) is now scoped to the logged-in user's own accounts
        # unless they're an admin.
        if ctx.get("is_admin"):
            user_account_ids = None
        else:
            user_account_ids = [
                a_id for (a_id,) in db.query(_ExecutorAccount.id).filter(
                    _ExecutorAccount.user_id == ctx["user"].id
                ).all()
            ]

        def _scope_to_user(query):
            return query if user_account_ids is None else query.filter(_ExecutorOrder.account_id.in_(user_account_ids))

        status_rows = db.query(_TravelerPlan.status, func.count(_TravelerPlan.id)).filter(
            _TravelerPlan.symbol == "BTC/USDT").group_by(_TravelerPlan.status).all()
        status_counts = {row[0]: row[1] for row in status_rows}

        # Desk-page build (2026-11-xx): same optional, real date-range
        # filter as /api/dashboard/overview's own fix -- omitting `days`
        # reproduces the exact prior "every closed order, no window"
        # behavior, so no existing caller changes behavior.
        closed_orders_q = _scope_to_user(db.query(_ExecutorOrder.exit_time, _ExecutorOrder.realized_pnl_r).filter(
            _ExecutorOrder.traveler_plan_id.isnot(None),
            _ExecutorOrder.realized_pnl_r.isnot(None),
        ))
        if days is not None:
            closed_orders_q = closed_orders_q.filter(_ExecutorOrder.exit_time >= datetime.utcnow() - timedelta(days=days))
        # Cumulative R across every resolved (closed) Traveler-linked
        # order, ordered by exit time -- real realized_pnl_r sum, not a
        # hardcoded +-1.0, same principle the retired CampaignLog version
        # of this KPI already established.
        closed_orders = closed_orders_q.order_by(_ExecutorOrder.exit_time).all()
        cumulative = 0.0
        pnl_series = []
        for exit_time, r in closed_orders:
            cumulative += r
            pnl_series.append({
                "date": exit_time.strftime("%Y-%m-%d") if exit_time else None,
                "cumulative": round(cumulative, 4),
            })

        plans = db.query(_TravelerPlan).filter(
            _TravelerPlan.symbol == "BTC/USDT").order_by(_TravelerPlan.id.desc()).limit(50).all()
        plan_ids = [p.id for p in plans]
        # One query for every linked order, LIVE-preferred per plan --
        # ordered id-desc so the first order seen per plan_id is already
        # its most recent, then upgraded to a LIVE row if one exists,
        # mirroring the admin traveler-plan-status route's own selection
        # without an extra query per row.
        order_by_plan = {}
        for o in _scope_to_user(db.query(_ExecutorOrder).filter(
            _ExecutorOrder.traveler_plan_id.in_(plan_ids)
        )).order_by(_ExecutorOrder.id.desc()).all():
            existing = order_by_plan.get(o.traveler_plan_id)
            if existing is None or (o.mode == "LIVE" and existing.mode != "LIVE"):
                order_by_plan[o.traveler_plan_id] = o

        trades_data = []
        for p in plans:
            order = order_by_plan.get(p.id)
            entry_price = None
            if p.direction == "LONG":
                entry_price = p.breakout_trigger
            elif p.direction == "SHORT":
                entry_price = p.breakdown_trigger
            r_pnl = f"{order.realized_pnl_r:+.4f}R" if (order and order.realized_pnl_r is not None) else None
            trades_data.append({
                "date_key": p.date_key, "direction": p.direction, "status": p.status,
                "entry_price": entry_price, "stop_price": p.stop_price, "t1_price": p.t1_price,
                "exit_reason": order.exit_reason if order else None,
                "realized_pnl": r_pnl,
            })
        return JSONResponse({"ok": True, "status_counts": status_counts,
                             "pnl_series": pnl_series, "trades": trades_data})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# ------------------------------------------------------------------
# Desk-page build (2026-11-xx): CME and Alt Matrix never had an
# overview/history pair at all -- cme_radar.py/alt_matrix_radar.py only
# expose raw recent-10-orders, no aggregation. Mirrors /api/dashboard/
# overview + /api/dashboard/mas-history's own shape and scoping pattern
# exactly (is_admin -> every account, else the logged-in user's own
# account_ids only), reading CMEOrder/AltMatrixOrder instead of
# ExecutorOrder. Both CME and Alt Matrix already have a dollar P&L column
# (dollar_pnl / realized_pnl_usd) -- Traveler's own ExecutorOrder didn't
# until this same build added realized_pnl_usd to it (see database.py).
# ------------------------------------------------------------------

def _account_ids_for_scope(ctx: Dict[str, Any], db: Session) -> Optional[list]:
    if ctx.get("is_admin"):
        return None
    return [a_id for (a_id,) in db.query(_ExecutorAccount.id).filter(
        _ExecutorAccount.user_id == ctx["user"].id
    ).all()]


@app.get("/api/dashboard/cme-overview")
async def api_dashboard_cme_overview(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        from sqlalchemy import func
        from database import CMEOrder as _CMEOrder
        account_ids = _account_ids_for_scope(ctx, db)

        q = db.query(_CMEOrder.realized_pnl_r, _CMEOrder.dollar_pnl).filter(_CMEOrder.realized_pnl_r.isnot(None))
        if account_ids is not None:
            q = q.filter(_CMEOrder.account_id.in_(account_ids)) if account_ids else q.filter(_CMEOrder.id.is_(None))
        if days is not None:
            q = q.filter(_CMEOrder.closed_at >= datetime.utcnow() - timedelta(days=days))
        rows = q.all()
        resolved_r = [r for (r, _u) in rows]
        net_usd = sum((u or 0.0) for (_r, u) in rows)
        win_rate = round(sum(1 for r in resolved_r if r > 0) / len(resolved_r) * 100, 1) if resolved_r else 0.0
        return JSONResponse({
            "ok": True, "closed_trades": len(resolved_r), "win_rate": win_rate,
            "net_r": round(sum(resolved_r), 4), "net_usd": round(net_usd, 2),
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/dashboard/cme-history")
async def api_dashboard_cme_history(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        from database import CMEOrder as _CMEOrder
        account_ids = _account_ids_for_scope(ctx, db)

        q = db.query(_CMEOrder).filter(_CMEOrder.realized_pnl_r.isnot(None))
        if account_ids is not None:
            q = q.filter(_CMEOrder.account_id.in_(account_ids)) if account_ids else q.filter(_CMEOrder.id.is_(None))
        if days is not None:
            q = q.filter(_CMEOrder.closed_at >= datetime.utcnow() - timedelta(days=days))
        orders = q.order_by(_CMEOrder.closed_at).all()

        cumulative_usd = 0.0
        pnl_series = []
        trades = []
        for o in orders:
            cumulative_usd += (o.dollar_pnl or 0.0)
            pnl_series.append({"date": o.closed_at.strftime("%Y-%m-%d") if o.closed_at else None, "cumulative_usd": round(cumulative_usd, 2)})
            trades.append({
                "symbol": o.symbol, "direction": o.direction, "entry_fill_price": o.entry_fill_price,
                "exit_price": o.exit_price, "exit_reason": o.exit_reason,
                "exit_price_source": o.exit_price_source, "entry_price_source": o.entry_price_source,
                "realized_pnl_r": o.realized_pnl_r, "dollar_pnl": o.dollar_pnl,
                "closed_at": o.closed_at.isoformat() if o.closed_at else None,
            })
        approximated = sum(1 for t in trades if (t.get("exit_price_source") or "") not in ("", "BROKER_FILL"))
        return JSONResponse({"ok": True, "pnl_series": pnl_series, "trades": trades, "approximated_trades": approximated})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/dashboard/alt-matrix-overview")
async def api_dashboard_alt_matrix_overview(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        from database import AltMatrixOrder as _AltMatrixOrder
        account_ids = _account_ids_for_scope(ctx, db)

        q = db.query(_AltMatrixOrder.realized_pnl_r, _AltMatrixOrder.realized_pnl_usd).filter(_AltMatrixOrder.realized_pnl_r.isnot(None))
        if account_ids is not None:
            q = q.filter(_AltMatrixOrder.account_id.in_(account_ids)) if account_ids else q.filter(_AltMatrixOrder.id.is_(None))
        if days is not None:
            q = q.filter(_AltMatrixOrder.closed_at >= datetime.utcnow() - timedelta(days=days))
        rows = q.all()
        resolved_r = [r for (r, _u) in rows]
        net_usd = sum((u or 0.0) for (_r, u) in rows)
        win_rate = round(sum(1 for r in resolved_r if r > 0) / len(resolved_r) * 100, 1) if resolved_r else 0.0
        return JSONResponse({
            "ok": True, "closed_trades": len(resolved_r), "win_rate": win_rate,
            "net_r": round(sum(resolved_r), 4), "net_usd": round(net_usd, 2),
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.get("/api/dashboard/alt-matrix-history")
async def api_dashboard_alt_matrix_history(request: Request, db: Session = Depends(get_db), days: Optional[int] = None):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    try:
        from database import AltMatrixOrder as _AltMatrixOrder
        account_ids = _account_ids_for_scope(ctx, db)

        q = db.query(_AltMatrixOrder).filter(_AltMatrixOrder.realized_pnl_r.isnot(None))
        if account_ids is not None:
            q = q.filter(_AltMatrixOrder.account_id.in_(account_ids)) if account_ids else q.filter(_AltMatrixOrder.id.is_(None))
        if days is not None:
            q = q.filter(_AltMatrixOrder.closed_at >= datetime.utcnow() - timedelta(days=days))
        orders = q.order_by(_AltMatrixOrder.closed_at).all()

        cumulative_usd = 0.0
        pnl_series = []
        trades = []
        for o in orders:
            cumulative_usd += (o.realized_pnl_usd or 0.0)
            pnl_series.append({"date": o.closed_at.strftime("%Y-%m-%d") if o.closed_at else None, "cumulative_usd": round(cumulative_usd, 2)})
            trades.append({
                "symbol": o.symbol, "direction": o.direction, "entry_fill_price": o.entry_fill_price,
                "exit_price": o.exit_price, "exit_reason": o.exit_reason,
                "realized_pnl_r": o.realized_pnl_r, "realized_pnl_usd": o.realized_pnl_usd,
                "closed_at": o.closed_at.isoformat() if o.closed_at else None,
            })
        return JSONResponse({"ok": True, "pnl_series": pnl_series, "trades": trades})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# /api/dashboard/jewel removed 2026-08-30 -- analyzed the old JEWEL gate vs.
# outcome, both retired (jewel_specialist.py archived, nothing writes new
# JewelSnapshotLog rows). Would only ever show historical (frozen) data.
#
# /api/dashboard/newsletters removed 2026-08-30 -- NewsletterLog has been
# orphaned since publisher_crew.py was archived (2026-08-30, earlier commit);
# nothing writes to it. A newsletter viewer is also exactly what "no
# publication" rules out directly, not just incidentally dead.


# /api/dashboard/audits removed 2026-09-24 -- the "Internal System Audits"
# dashboard viewer, reading the last 5 SystemAuditLog rows. That table has
# had zero writers since the old Performance Auditor was archived
# 2026-08-17 (see run_weekly_scheduler()'s own removal note, same commit)
# -- the viewer had been permanently showing "no system audits yet" since
# then, with a message promising the next Sunday's scheduler run would
# populate it, which could never happen once that run became a no-op.


@app.get("/api/health/audit-heartbeat")
async def api_audit_heartbeat(request: Request, db: Session = Depends(get_db)):
    """
    Admin-only. Returns WRITING/DARK for session_audit_log and monitor_event_log.
    Polled by the admin page every 60 seconds. Silent failures surface here.
    """
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in") or not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)

    import datetime as _dt
    yesterday = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=2)).strftime("%Y-%m-%d")
    result: dict = {"ok": True, "session_audit_log": {}, "monitor_event_log": {}}

    try:
        from database import SessionAuditLog as _SAL
        _latest = db.query(_SAL).filter(_SAL.symbol == "BTC/USDT").order_by(_SAL.id.desc()).first()
        _cnt = db.query(_SAL).filter(_SAL.symbol == "BTC/USDT", _SAL.date_key >= yesterday).count()
        result["session_audit_log"] = {
            "status": "WRITING" if _latest else "DARK",
            "recent_count": _cnt,
            "last_date_key": _latest.date_key if _latest else None,
            "last_status": _latest.approval_status if _latest else None,
        }
    except Exception as _e:
        result["session_audit_log"] = {"status": "TABLE_MISSING", "error": str(_e)}

    try:
        from database import MonitorEventLog as _MEL
        _latest_m = db.query(_MEL).filter(_MEL.symbol == "BTC/USDT").order_by(_MEL.id.desc()).first()
        _cnt_m = db.query(_MEL).filter(_MEL.symbol == "BTC/USDT", _MEL.session_date >= yesterday).count()
        result["monitor_event_log"] = {
            "status": "WRITING" if _latest_m else "DARK",
            "recent_count": _cnt_m,
            "last_session_date": _latest_m.session_date if _latest_m else None,
            "last_poll_seq": _latest_m.poll_sequence if _latest_m else None,
        }
    except Exception as _e:
        result["monitor_event_log"] = {"status": "TABLE_MISSING", "error": str(_e)}

    return JSONResponse(result)


# ---------------------------------------------------------
# SYSTEM DIAGNOSTIC API (M2)
# ---------------------------------------------------------

@app.get("/api/v1/system/state")
async def get_system_state(request: Request, db: Session = Depends(get_db)):
    ctx = get_user_context(request, db)
    if not ctx.get("is_logged_in"):
        return JSONResponse({"ok": False, "error": "Unauthorized"}, status_code=401)
    if not ctx.get("is_admin"):
        return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
    
    try:
        # 1. active_sessions: query active SessionLock
        locks = db.query(SessionLock).all()
        active_sessions = [
            {
                "symbol": lock.symbol,
                "session_id": lock.session_id,
                "date_key": lock.date_key,
                "lock_time": lock.lock_time
            }
            for lock in locks
        ]

        # 2. active_runners: active runners list
        # "analysis_loop" removed 2026-09-23 (V2 Crown retirement, Audit-AI
        # surface retirement -- its scheduler is gone). "ledger_closing_
        # engine" removed 2026-09-24 (same retirement, Step 3e) -- its
        # background task (app.state.ledger_task) no longer starts at
        # boot; the module itself is untouched, kept for tests until
        # Step 3f's file deletion pass.
        active_runners = ["gravity_engine", "session_monitor"]

        # 3. macro_engine: real freshness check, not a frozen LLM narrative.
        # This used to read MacroNarrativeLog.wave_status with active always
        # hardcoded True -- MacroNarrativeLog has had zero writers since the
        # old LLM Senior Analyst pipeline was retired, so this was showing a
        # permanently frozen (potentially very old) value labeled ACTIVE
        # regardless of whether anything had actually run. The REAL macro
        # engine (kabroda_macro_engine.py, the ZigZag Elliott Wave scanner
        # subprocess) writes to gravity_memory with source=
        # "MACRO_ENGINE_CLASS_0", deleting and reinserting all of a symbol's
        # anchors with one shared timestamp on every run -- so MAX(timestamp)
        # for that source+symbol is exactly "when did the macro engine last
        # successfully complete a run," a real, honest signal.
        _latest_anchor = (
            db.query(GravityMemory)
            .filter(GravityMemory.symbol == "BTCUSDT", GravityMemory.source == "MACRO_ENGINE_CLASS_0")
            .order_by(GravityMemory.timestamp.desc())
            .first()
        )
        _anchor_ts = _latest_anchor.timestamp if _latest_anchor else None
        if _anchor_ts is not None and _anchor_ts.tzinfo is not None:
            _anchor_ts = _anchor_ts.replace(tzinfo=None)
        # Runs every 24h (gravity_engine.py) -- 30h window gives real buffer
        # before flagging stale without being so loose it hides a real outage.
        _macro_fresh = bool(_anchor_ts and (datetime.utcnow() - _anchor_ts) < timedelta(hours=30))
        macro_engine_data = {
            "symbol": "BTC/USDT",
            "latest_anchor": f"{_latest_anchor.level_type} @ ${_latest_anchor.price:,.2f}" if _latest_anchor else None,
            "last_run_at": _anchor_ts.isoformat() if _anchor_ts else None,
            "active": _macro_fresh,
        }

        # 4. recent_errors: system audit logs with ran_successfully == False.
        # SystemAuditLog has had zero writers since the old Performance
        # Auditor was archived, so this is currently always empty in
        # production -- kept anyway (not part of the misleading-macro_engine
        # fix's scope, and genuinely tested -- see test_f1_state_excessive_
        # errors's 50-row truncation check) rather than removed as a drive-by.
        errs = db.query(SystemAuditLog).filter(
            SystemAuditLog.ran_successfully == False
        ).order_by(SystemAuditLog.id.desc()).limit(50).all()

        recent_errors_list = [
            {
                "id": e.id,
                "symbol": e.symbol,
                "date_key": e.date_key,
                "audit_md": e.audit_md,
                "ran_successfully": e.ran_successfully,
                "created_at": e.created_at.isoformat() if e.created_at else None
            }
            for e in errs
        ]

        return JSONResponse({
            "ok": True,
            "active_sessions": active_sessions,
            "active_runners": active_runners,
            "scheduler_health": scheduler_health_registry,
            "macro_engine": macro_engine_data,
            "recent_errors": recent_errors_list
        })
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# /api/v1/system/session-energy (the "Live System" dashboard tab) removed
# 2026-08-30, alongside battlebox_pipeline.py being stripped to only what the
# calibrated gate + forward-audit trail actually need. Andy's call: the tab
# itself was junk, not worth preserving separately. macro_bias/micro_bias
# (battlebox_pipeline.py's _calculate_weekly_force()/_calculate_168h_micro_
# bias()) no longer exist at all; bias_model (daily_lean/permission_state,
# from sse_engine.py) is untouched and still flows through the packet, it
# just has no reader left now that this was its only consumer.
# suite_dashboard.html's Live System tab UI removed alongside it.


# GET /api/v1/system/audit-suggestions and GET /api/v1/system/trades
# removed 2026-09-23 (V2 Crown retirement, Audit-AI surface retirement,
# see /admin/export-audit-ledger's own removal comment above for the full
# batch) -- both were 100% CampaignLog/DailyAuditLog/AuditSuggestionLog-
# sourced with no Traveler equivalent, per Andy's explicit "retire
# entirely" ruling.

# GET /api/v1/system/parameters and GET /api/v1/system/errors removed
# 2026-09-23 -- Andy's call during the strategic site audit. Both were
# already dead in practice, unrelated to V2/Traveler: parameters returned
# hardcoded literals never wired to any real config source; errors read
# SystemAuditLog, which has had zero live writers since the Performance
# Auditor was archived (always reported "all systems operational"
# regardless of real state). Their frontend tabs (Parameters, Errors) and
# every dedicated test in tests/test_e2e.py were removed in the same pass
# -- see suite_dashboard.html's own removal comment and V2_RETIREMENT_MAP.md
# for the full dashboard tab-by-tab audit this followed.


# POST /api/v1/system/analysis (no suffix) removed 2026-09-23 (V2 Crown
# retirement, Audit-AI surface retirement) -- CampaignLog-sourced (30-day
# win rate/PnL) and, separately, confirmed to have zero frontend caller
# anywhere in this repo -- it was the ONLY route that ever wrote to
# SystemAnalysisReport, so the "Recent Reports" list and single-report
# view below were already unreachable from any real UI before that
# removal. AnalysisRequest (its now-unused request-body Pydantic model)
# removed with it.
#
# GET /api/v1/system/analysis/recent and GET /api/v1/system/analysis/
# {analysis_id} removed 2026-09-24, completing the cleanup -- with the
# writer already gone since 2026-09-23, both routes could only ever
# return an empty list / 404, and the dashboard's "Recent Reports" card
# that called the first one is removed in the same pass.

# POST /api/v1/system/analysis/trigger removed 2026-09-23 (V2 Crown
# retirement, Audit-AI surface retirement) -- this was the live dashboard's
# "Run Analysis" button, calling _run_analysis_loop_body() (also removed,
# see its own former definition site) which wrote CampaignLog-derived
# stats into AuditSuggestionLog (also removed). Its 12h background
# scheduler (run_analysis_loop_scheduler(), analysis_loop_task) is removed
# from lifespan() in the same commit -- see that function's own former
# definition site and lifespan()'s removal comment.


# ==============================================================================
# ARCHIVED 2026-08-17 -- Kabroda Audit REBUILD_PLAN.md
# Removed: /api/v1/system/signal-accuracy(/trigger), /api/v1/system/alerts
# (+/{id}/resolve), /api/v1/system/flagging/trigger, /api/v1/system/signal-
# weights, /api/v1/system/accuracy-report(/trigger). All eight routes
# fronted signal_accuracy_tracker.py / signal_flagging_engine.py /
# signal_weight_manager.py / accuracy_report_generator.py -- confirmed
# record-only, never read by any live decision path (AUDIT_FINDINGS.md
# #43-48, #21-22). Modules moved to _archive/. Any admin-dashboard UI
# element that called these will fail client-side (404), not server-side.
# ==============================================================================

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    error_trace = traceback.format_exc()
    print(f"CRITICAL CRASH:\n{error_trace}") 
    return HTMLResponse(
        content=f"""
        <div style="background-color: #0f172a; color: #ef4444; padding: 40px; font-family: 'JetBrains Mono', monospace; min-height: 100vh; box-sizing: border-box;">
            <h1 style="border-bottom: 2px solid #ef4444; padding-bottom: 10px; margin-top:0;">🚨 FATAL SYSTEM CRASH 🚨</h1>
            <p style="color: #cbd5e1; font-size: 14px;">The execution sequence failed. Here is the exact internal autopsy of the code:</p>
            <pre style="background: #020617; padding: 20px; border: 1px solid #334155; border-radius: 8px; overflow-x: auto; font-size: 12px; line-height: 1.5;">{error_trace}</pre>
        </div>
        """,
        status_code=500
    )