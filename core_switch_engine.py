# core_switch_engine.py
# ==============================================================================
# CORE SWITCH -- the daily loop (the long-term BTC track).
# Spec: Kabroda AI Brain repo ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md.
#
# Once per UTC day, from 00:02 UTC:
#   1. read completed Bitunix BTCUSDT daily closes (core_switch_market);
#   2. mode for today = UP if yesterday's close > its 50-day average, else
#      FLAT (core_switch_signal.evaluate -- the Brain's tested rule);
#   3. act ONLY on a change: FLAT->UP = 1x long, UP->FLAT = close the long.
#
# One CoreSwitchDay row per account per day records the signal, the action
# and the result. A row in a terminal status is never processed again
# (restart-safe, no double orders). Only accounts with a CoreSwitchConfig row
# with enabled=True AND market_type == "CORE_SWITCH" are touched -- a
# dedicated account the Traveler skips (executor_engine._process_traveler_
# account), so the two can never fight over one BTCUSDT position.
#
# DRY_RUN: no exchange call at all; the fill is simulated at yesterday's close
# with the Bitunix taker fee, and the book moves exactly as LIVE's would. The
# GLOBAL kill switch does not stop DRY_RUN (it places no order); the account's
# own kill switch does (2026-12-05: the global switch, on since 11-15 for the
# removed Traveler, would otherwise block every practice switch day).
# LIVE: global Live Orders switch ON, account tradeable (kill switches), the
# real position matches the system's book (else MISMATCH: alert, no order),
# 1x ISOLATION verified before any entry, at least MIN_FUNDS_RATIO of the book
# available in USDT.
#
# Windows: data is awaited until 00:30 UTC (then SKIPPED_NO_DATA + alert);
# orders are placed only until 06:00 UTC (then MISSED_WINDOW + alert) --
# the tests trade at the close, a much later switch is a different trade.
# Up to 3 attempts (one per minute) for a failed order, then ERROR + alert.
# The book ignores funding paid (not fetched); the Brain's monthly
# reconciliation against forward_track.py covers it (spec section 5).
# ==============================================================================

from __future__ import annotations

import asyncio
import datetime
import traceback
from typing import Any, Dict, List, Optional, Tuple

import core_switch_market
import core_switch_signal
import executor_accounts
import executor_control
from database import SessionLocal, CoreSwitchConfig, CoreSwitchDay, ExecutorAccount

UTC = datetime.timezone.utc
MARKET_TYPE = "CORE_SWITCH"
TAKER_FEE = 0.0006                      # CANON Bitunix taker (simulated fills; real fills carry their own price)
START_AFTER = datetime.time(0, 2)
DATA_DEADLINE = datetime.time(0, 30)
ACT_DEADLINE = datetime.time(6, 0)
MAX_ATTEMPTS = 3
TICK_SECONDS = 60
# LIVE entry size = min(book equity, MARGIN_BUFFER x available USDT), priced at
# the latest 5m close. Funding paid while long lowers the real balance but not
# the book, and the fee plus any move since 00:00 need margin room; below
# MIN_FUNDS_RATIO x book the gap is more than funding explains -> REFUSED.
MARGIN_BUFFER = 0.98
MIN_FUNDS_RATIO = 0.90
TERMINAL = {"DONE", "SKIPPED_NO_DATA", "MISSED_WINDOW", "BLOCKED", "PAUSED", "MISMATCH", "REFUSED", "ERROR"}


def _alert(account: ExecutorAccount, text: str) -> None:
    try:
        import notify
        notify.send_account_telegram("problem", f"⚠️ Core Switch: {text}", account.id)
        notify.send_account_email(f"Core Switch alert ({account.label})", text, account.id, category="problem")
    except Exception as e:
        print(f"|| CORE SWITCH || alert failed for account {account.id}: {e}")


def _notify_switch(account: ExecutorAccount, row: CoreSwitchDay) -> None:
    try:
        import notify
        live = row.account_mode == "LIVE"
        what = "now LONG BTC (1x)" if row.action == "ENTER_LONG" else "now FLAT"
        text = (f"Core Switch {'' if live else '[DRY RUN] '}{row.day_key}: mode {row.mode}, {what}. "
                f"Close {row.close_prev:.1f} vs 50-day {row.sma50_prev:.1f}. "
                f"Qty {row.qty} at {row.fill_price}.")
        if live:
            notify.send_account_telegram("fill", text, account.id)
        notify.send_account_email(f"Core Switch: {row.mode} ({account.label})", text, account.id)
    except Exception as e:
        print(f"|| CORE SWITCH || switch notification failed for account {account.id}: {e}")


def _audit(db, account: ExecutorAccount, event: str, message: str, detail: Optional[Dict[str, Any]] = None) -> None:
    executor_accounts.write_audit(db, event, f"CORE SWITCH: {message}", account_id=account.id, detail=detail)


def enabled_accounts(db) -> List[Tuple[ExecutorAccount, CoreSwitchConfig]]:
    out = []
    for cfg in db.query(CoreSwitchConfig).filter(CoreSwitchConfig.enabled.is_(True)).order_by(CoreSwitchConfig.account_id).all():
        acct = db.query(ExecutorAccount).filter_by(id=cfg.account_id).first()
        if acct is not None and (acct.market_type or "") == MARKET_TYPE:
            out.append((acct, cfg))
    return out


def _day_row(db, account_id: int, day_key: str) -> CoreSwitchDay:
    row = db.query(CoreSwitchDay).filter_by(account_id=account_id, day_key=day_key).first()
    if row is None:
        row = CoreSwitchDay(account_id=account_id, day_key=day_key, status="PENDING", attempts=0)
        db.add(row)
        db.flush()
    return row


def _book_after_entry(cfg: CoreSwitchConfig, qty: float, price: float, fee_usd: float, position_id: Optional[str]) -> None:
    cfg.position_qty, cfg.position_entry_price, cfg.position_id = qty, price, position_id
    cfg.book_equity_usd = (cfg.book_equity_usd or 0.0) - fee_usd


def _book_after_exit(cfg: CoreSwitchConfig, exit_price: float, fee_usd: float) -> float:
    pnl = (cfg.position_qty or 0.0) * (exit_price - (cfg.position_entry_price or exit_price))
    cfg.book_equity_usd = (cfg.book_equity_usd or 0.0) + pnl - fee_usd
    cfg.position_qty, cfg.position_entry_price, cfg.position_id = None, None, None
    return pnl


async def process_account(db, account: ExecutorAccount, cfg: CoreSwitchConfig, day: datetime.date,
                          closes, now_utc: datetime.datetime, executor=None) -> CoreSwitchDay:
    """One account, one day. Safe to call every minute: a terminal row is left alone."""
    row = _day_row(db, account.id, day.isoformat())
    if row.status in TERMINAL:
        return row
    row.account_mode = (account.mode or "DRY_RUN").upper()
    now_t = now_utc.time()

    sig = core_switch_signal.evaluate(closes, day)
    row.mode, row.close_prev, row.sma50_prev = sig["mode"], sig["close_prev"], sig["sma_prev"]
    if sig["mode"] is None:
        if now_t < DATA_DEADLINE:
            row.status, row.note = "WAITING_DATA", sig["reason"]
            return row
        row.status, row.note = "SKIPPED_NO_DATA", sig["reason"]
        _audit(db, account, "ERROR", f"no signal for {row.day_key}: {sig['reason']}")
        _alert(account, f"no signal for {row.day_key} ({sig['reason']}); nothing done, position unchanged")
        return row

    prev_mode = "UP" if (cfg.position_qty or 0) > 0 else "FLAT"
    row.prev_mode = prev_mode
    row.action = core_switch_signal.action_for(prev_mode, sig["mode"])

    if cfg.book_equity_usd is None:
        cfg.book_equity_usd = cfg.allocation_usd
    mark = core_switch_signal.mark_equity(cfg.book_equity_usd or 0.0, cfg.position_qty, cfg.position_entry_price, sig["close_prev"])
    row.mark_equity_usd = mark
    if cfg.high_water_usd is None or mark > cfg.high_water_usd:
        cfg.high_water_usd = mark

    if cfg.paused:
        row.status, row.note = "PAUSED", f"paused: {cfg.paused_reason}"
        return row
    if core_switch_signal.drawdown_breached(mark, cfg.high_water_usd, cfg.drawdown_pause_pct):
        cfg.paused, cfg.paused_at = True, now_utc.replace(tzinfo=None)
        cfg.paused_reason = (f"equity {mark:.2f} is more than {cfg.drawdown_pause_pct:.0%} below its high "
                             f"{cfg.high_water_usd:.2f} -- stop and review (spec section 6)")
        row.status, row.note = "PAUSED", cfg.paused_reason
        _audit(db, account, "ERROR", cfg.paused_reason)
        _alert(account, cfg.paused_reason)
        return row

    live = row.account_mode == "LIVE"

    if row.action == "HOLD" and not live:
        row.status, row.note = "DONE", f"hold {sig['mode']} ({sig['reason']})"
        return row

    if row.action != "HOLD" and now_t >= ACT_DEADLINE:
        row.status, row.note = "MISSED_WINDOW", f"{row.action} not placed before {ACT_DEADLINE} UTC; a human decides"
        _audit(db, account, "ERROR", row.note)
        _alert(account, f"{row.day_key}: {row.note}")
        return row

    tradeable, why = executor_accounts.is_account_tradeable(db, account, include_global=live)
    if not tradeable and row.action != "HOLD":
        row.status, row.note = "BLOCKED", why
        _audit(db, account, "SKIPPED", f"{row.action} blocked: {why}")
        _alert(account, f"{row.day_key}: {row.action} blocked ({why}); position unchanged")
        return row

    if not live:
        price = sig["close_prev"]
        if row.action == "ENTER_LONG":
            qty = (cfg.book_equity_usd or 0.0) / price
            fee = qty * price * TAKER_FEE
            _book_after_entry(cfg, qty, price, fee, None)
        else:
            qty = cfg.position_qty
            fee = (qty or 0.0) * price * TAKER_FEE
            _book_after_exit(cfg, price, fee)
        row.qty, row.fill_price, row.fee_usd = qty, price, fee
        row.status, row.note = "DONE", f"DRY_RUN simulated at yesterday's close ({sig['reason']})"
        _audit(db, account, "DRY_RUN", f"{row.day_key} {row.action} simulated qty {qty:.6f} at {price:.1f}")
        _notify_switch(account, row)
        return row

    # ---------------- LIVE
    if executor is None:
        import core_switch_executor as executor
    if row.action != "HOLD" and not executor_control.is_live_orders_enabled(db):
        row.status, row.note = "BLOCKED", "global Live Orders switch is OFF"
        _audit(db, account, "SKIPPED", f"{row.action} blocked: Live Orders OFF")
        _alert(account, f"{row.day_key}: {row.action} blocked (Live Orders OFF); position unchanged")
        return row
    try:
        client = executor.client_for(account)
        pos, err = await executor.read_long_position(client)
    except Exception as e:
        pos, err = None, f"exception: {e}"
    if err:
        return _attempt_failed(db, account, row, f"position read failed: {err}")
    actual = "UP" if pos is not None else "FLAT"

    if actual != prev_mode:
        # Resume after a crash between a placed order and its bookkeeping: our own
        # order is on record and the exchange already shows the target state.
        if row.exchange_order_id and actual == sig["mode"] and row.action == "ENTER_LONG" and pos is not None:
            _book_after_entry(cfg, float(pos.get("qty") or 0), float(pos["avgOpenPrice"]), 0.0, str(pos["positionId"]))
            row.qty, row.fill_price = cfg.position_qty, cfg.position_entry_price
            row.status, row.note = "DONE", "resumed: entry already filled on the exchange"
            return row
        row.status = "MISMATCH"
        row.note = f"exchange shows {actual}, Core Switch's book says {prev_mode}; no order placed, a human must check"
        _audit(db, account, "ERROR", row.note, detail={"position": pos})
        _alert(account, f"{row.day_key}: {row.note}")
        return row

    if row.action == "HOLD":
        row.status, row.note = "DONE", f"hold {sig['mode']}; exchange position matches ({sig['reason']})"
        return row

    row.attempts = (row.attempts or 0) + 1
    if row.action == "ENTER_LONG":
        ok, why = await executor.verify_one_x_isolated(client)
        if not ok:
            row.status, row.note = "REFUSED", why
            _audit(db, account, "ERROR", f"entry refused: {why}")
            _alert(account, f"{row.day_key}: entry refused -- {why}")
            return row
        book = cfg.book_equity_usd or 0.0
        avail = await executor.available_usdt(client)
        if avail is None or avail < MIN_FUNDS_RATIO * book:
            row.status = "REFUSED"
            row.note = (f"available USDT {avail} is below {MIN_FUNDS_RATIO:.0%} of the book ({book:.2f}); "
                        f"more missing than funding explains -- a human must check")
            _audit(db, account, "ERROR", row.note)
            _alert(account, f"{row.day_key}: {row.note}")
            return row
        notional = min(book, avail * MARGIN_BUFFER)
        price = await executor.current_price() or sig["close_prev"]
        res = await executor.open_long(client, notional, price)
        if res.get("order_id"):
            row.exchange_order_id = str(res["order_id"])
        if not res.get("ok"):
            return _attempt_failed(db, account, row, res.get("error", "entry failed"))
        fee = res.get("fee")
        if fee is None:
            fee = res["qty"] * res["fill_price"] * TAKER_FEE
        _book_after_entry(cfg, res["qty"], res["fill_price"], fee, res.get("position_id"))
        row.qty, row.fill_price, row.fee_usd = res["qty"], res["fill_price"], fee
    else:
        res = await executor.close_long(client, cfg.position_id or str(pos["positionId"]))
        if not res.get("ok"):
            return _attempt_failed(db, account, row, res.get("error", "exit failed"))
        exit_price = res.get("exit_price") or sig["close_prev"]
        qty = cfg.position_qty
        fee = (qty or 0.0) * exit_price * TAKER_FEE
        _book_after_exit(cfg, exit_price, fee)
        row.qty, row.fill_price, row.fee_usd = qty, exit_price, fee
        row.note = (f"exit price approximated at the last Bitunix 5m close; exchange position totals: "
                    f"fee {res.get('fee')}, realized PnL {res.get('realized_pnl')}")
    row.status = "DONE"
    _audit(db, account, "ORDER_PLACED", f"{row.day_key} {row.action} qty {row.qty} at {row.fill_price}")
    _notify_switch(account, row)
    return row


def _attempt_failed(db, account: ExecutorAccount, row: CoreSwitchDay, error: str) -> CoreSwitchDay:
    row.note = f"attempt {row.attempts}: {error}"
    _audit(db, account, "ERROR", f"{row.day_key} {row.action}: {row.note}")
    if (row.attempts or 0) >= MAX_ATTEMPTS:
        row.status = "ERROR"
        _alert(account, f"{row.day_key}: {row.action} failed {row.attempts} times ({error}); stopped for today")
    else:
        row.status = "PENDING"
    return row


async def run_once(now_utc: Optional[datetime.datetime] = None, closes=None, executor=None) -> int:
    """One tick for every enabled account. Returns how many accounts were processed."""
    now_utc = now_utc or datetime.datetime.now(UTC)
    if now_utc.time() < START_AFTER:
        return 0
    day = now_utc.date()
    db = SessionLocal()
    try:
        pairs = enabled_accounts(db)
        if not pairs:
            return 0
        def _done(a):
            r = db.query(CoreSwitchDay).filter_by(account_id=a.id, day_key=day.isoformat()).first()
            return r is not None and r.status in TERMINAL
        if all(_done(a) for a, _ in pairs):
            return 0
        if closes is None:
            closes = await core_switch_market.fetch_completed_daily_closes(now_ts=now_utc.timestamp())
        n = 0
        for account, cfg in pairs:
            try:
                await process_account(db, account, cfg, day, closes, now_utc, executor=executor)
                db.commit()
                n += 1
            except Exception as e:
                db.rollback()
                print(f"|| CORE SWITCH || account {account.id} failed: {e}\n{traceback.format_exc()}")
        return n
    finally:
        db.close()


async def run_core_switch_loop() -> None:
    print("|| CORE SWITCH || daily loop started")
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"|| CORE SWITCH || tick failed: {e}\n{traceback.format_exc()}")
        await asyncio.sleep(TICK_SECONDS)
