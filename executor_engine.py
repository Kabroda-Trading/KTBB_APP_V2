# executor_engine.py
# ==============================================================================
# EXECUTOR ENGINE -- orchestration for GATE_TRAVELER's own fill event,
# process_traveler_fill(), called from traveler_plan_engine.py on
# TravelerPlan's ARMED/FILLED transition.
#
# process_traveler_fill() iterates every active ExecutorAccount, each in
# its OWN try/except -- one account's failure must never affect another's,
# and (critically) nothing in here may ever raise back into the caller,
# which would put the real TravelerPlan write at risk. Per account: all
# COMPUTATION happens first, in plain Python, via executor_plan_builder's
# pure function (which CAN raise); only once that has fully succeeded are
# ExecutorOrder/ExecutorAuditLog objects constructed and db.add()-ed. This
# ordering is deliberate -- see the design plan's own note on why this
# codebase doesn't use SQLAlchemy SAVEPOINT/nested transactions (never
# used anywhere here, and SQLite -- used in every test in this repo --
# has a well-known pysqlite quirk with them). Doing all computation
# before any db.add() gets the same "a bug never leaves partial dirty
# state" property without a new, unproven transaction pattern.
#
# 2026-09-24 (V2 Crown retirement, Step 3f-ii): _process_account()/
# process_fill() (v1/v2's own TradePlan-fill orchestration, GATE_V2-only)
# deleted along with executor_live_engine.py, dry_run_split_engine.py,
# and mgmt_split_dry_run.py -- nothing else in the live codebase reaches
# them. _process_traveler_account()/process_traveler_fill() below are
# structurally independent and untouched by this retirement.
# ==============================================================================

from __future__ import annotations

import json
from typing import Any, Dict

from sqlalchemy.orm import Session

import executor_accounts
import executor_control
import executor_plan_builder
from database import ExecutorAccount, ExecutorAuditLog, ExecutorOrder, TravelerPlan

_ORDER_COLUMNS = set(ExecutorOrder.__table__.columns.keys())


def _audit_event_type(order_dict: Dict[str, Any]) -> str:
    decision = order_dict.get("decision")
    if decision == "WOULD_PLACE":
        return "ORDER_WOULD_PLACE"
    if decision == "REJECTED" and order_dict.get("liquidation_check_passed") is False:
        return "LIQUIDATION_CHECK_FAILED"
    return "ORDER_REJECTED"


async def _process_traveler_account(
    db: Session, traveler_plan_row: TravelerPlan, account: ExecutorAccount, is_rearm: bool = False,
) -> None:
    """GATE_TRAVELER's counterpart to _process_account() above -- fires on
    TravelerPlan's own FILLED transition (traveler_plan_engine.py), never
    on TradePlan's. Skips every account NOT explicitly set to GATE_
    TRAVELER, symmetric to _process_account()'s own skip for GATE_V2.

    is_rearm (2026-10-06, R1 re-arm): threaded straight through to
    build_hypothetical_traveler_order() -- see that function's own
    docstring. Also changes which pair of TravelerPlan timestamp/price
    fields the DRY_RUN bookkeeping stamp below reads (rearm_fill_price/
    rearm_fill_time vs. the primary's own fill_price/fill_time)."""
    # 2026-11-10 (CME_AND_TRAVELER_LIVE_AUDIT_2026_11_10.md anomaly #1) --
    # a CME futures account (exchange='tradovate', market_type='CME_FUTURES')
    # must never be driven through the crypto executor path: Account 17
    # (Andy_CME_Funds) was observed attempting a BTC/USDT Bitunix order with
    # its Tradovate credentials, failing with `code=10003 Token invalid`.
    # CME order placement is owned by cme_engine.py/cme_executor.py entirely;
    # this GATE_TRAVELER crypto path is only ever valid for Bitunix crypto
    # accounts. Skip CME accounts BEFORE any sizing/order construction so
    # they never even reach build_hypothetical_traveler_order().
    if (account.exchange or "").strip().lower() == "tradovate" or (account.market_type or "") == "CME_FUTURES":
        return
    # 2026-12-05 (Core Switch, Brain ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md): an
    # account dedicated to Core Switch holds its own 1x BTCUSDT long; a
    # Traveler order on the same account would fight over that one position.
    if (account.market_type or "") == "CORE_SWITCH":
        return
    if executor_accounts.gate_profile_of(account) != "GATE_TRAVELER":
        return
    risk_state = executor_accounts.get_or_init_risk_state(db, account)

    order_dict = await executor_plan_builder.build_hypothetical_traveler_order(
        db, traveler_plan_row, account, risk_state, is_rearm=is_rearm,
    )

    if account.mode == "PAPER":
        raise NotImplementedError("PAPER execution is not built yet")

    order_dict["tier"] = None   # GATE_TRAVELER has no tier concept
    order_dict["gate_profile_used"] = executor_accounts.gate_profile_of(account)
    order_dict["mgmt_profile_used"] = executor_accounts.mgmt_profile_of(account)
    # DRY_RUN never gets a real exchange fill-confirmation callback (unlike
    # v1/v2's LIVE path, check_entry_fill_and_place_exits()) -- the
    # TravelerPlan's own trigger touch fill (already confirmed, real market
    # data) IS the entry fill, known at order-creation time. Sets
    # management_state to a real, watchable state immediately so
    # traveler_plan_engine.py's MGMT_E1_STACK poll (mgmt_e1_stack.py) picks
    # it up on the very next cycle, rather than sitting at PENDING_ENTRY
    # forever (the pre-existing gap for v1/v2's own DRY_RUN orders, which
    # this file does not attempt to fix -- flagged separately, out of this
    # step's scope).
    # DRY_RUN only (2026-09-21 audit, mirrors _process_account()'s own
    # `account.mode == "DRY_RUN"` gate above). This block used to be
    # ungated because LIVE was refused here at the time it was written; once
    # P3 lifted the refusal it kept stamping the DRY_RUN booking (fill price,
    # fill time, ENTRY_FILLED_ORDERS_PLACED) onto LIVE rows -- a fill that had
    # not happened, and a row the simulated E1 walk could then drive to a
    # terminal state while a real position was still open. A LIVE row's fill
    # comes from the exchange (executor_live_e1_engine.py), never from here.
    if account.mode == "DRY_RUN" and order_dict.get("decision") == "WOULD_PLACE":
        if is_rearm:
            order_dict["entry_fill_price"] = traveler_plan_row.rearm_fill_price
            order_dict["entry_fill_time"] = traveler_plan_row.rearm_fill_time
        else:
            order_dict["entry_fill_price"] = traveler_plan_row.fill_price
            order_dict["entry_fill_time"] = traveler_plan_row.fill_time
        order_dict["management_state"] = "ENTRY_FILLED_ORDERS_PLACED"
    filtered = {k: v for k, v in order_dict.items() if k in _ORDER_COLUMNS}
    order = ExecutorOrder(**filtered)
    db.add(order)
    db.flush()  # populate order.id for the audit row below

    db.add(ExecutorAuditLog(
        account_id=account.id, traveler_plan_id=traveler_plan_row.id, executor_order_id=order.id,
        event_type=_audit_event_type(order_dict), actor="system",
        message=f"{order_dict.get('decision')}: {order_dict.get('decision_reason')}",
        detail_json=json.dumps(order_dict, default=str),
    ))

    if account.mode == "LIVE" and order_dict.get("decision") == "WOULD_PLACE":
        # P3 (CC_INTERFACE.md HARD PRE-LIVE BLOCKER, Kabroda AI Brain repo,
        # 2026-09-20 -- Brain spec delivered + Andy-confirmed 14:40/14:50 CT):
        # wired to real order placement now that executor_live_e1_engine.py
        # exists. Before this, the refusal here was the ONLY thing
        # preventing a real fill from reaching executor_live_engine.py's
        # own check_entry_fill_and_place_exits() -- which is hard-coded to
        # MGMT_SPLIT's shape and would place a wrong-sized T1 then crash on
        # T3 (order_row.t3_price is always None for a traveler order). The
        # new engine places ONLY the exchange stop + a full-qty resting T1
        # limit, with all other exits (C5/BBWP/TIME) dynamic and market-
        # close, per the Brain's own spec. Same two-layer safety gate
        # _process_account() already enforces for v2, mirrored exactly.
        if not executor_control.is_live_orders_enabled(db):
            executor_accounts.write_audit(
                db, "ERROR",
                f"LIVE-mode GATE_TRAVELER account {account.id} skipped real order placement -- "
                f"global Live Orders switch is OFF (traveler_plan_id={traveler_plan_row.id})",
                account_id=account.id, traveler_plan_id=traveler_plan_row.id, executor_order_id=order.id, actor="system")
            return
        policy = executor_accounts.get_or_init_sizing_policy(db, account)
        if not executor_accounts.sizing_preset_confirmed(policy):
            executor_accounts.write_audit(
                db, "ERROR",
                f"LIVE-mode GATE_TRAVELER account {account.id} skipped real order placement -- "
                f"no sizing choice has ever been explicitly saved (still the untouched default) -- "
                f"go to Sizing Policy and click SAVE before this account can trade again "
                f"(traveler_plan_id={traveler_plan_row.id})",
                account_id=account.id, traveler_plan_id=traveler_plan_row.id, executor_order_id=order.id, actor="system")
            return
        db.flush()
        import executor_live_e1_engine
        await executor_live_e1_engine.place_traveler_entry_order(db, account, traveler_plan_row, order)


async def process_traveler_cross(db: Session, traveler_plan_row: TravelerPlan) -> None:
    """2026-09-27 (Andy ruling 14:55 CT, item 3 -- root cause of the same-
    day incident): fires on the WAITING_CROSS -> WAITING_TOUCH transition
    (traveler_plan_engine.py), i.e. the confirmed cross + gate pass -- NOT
    on the candle-simulated touch/fill. LIVE accounts ONLY: this is where
    the real resting POST_ONLY limit gets placed on the exchange, at the
    trigger, the moment the setup is confirmed live -- matching spec §D2
    ("a resting limit is placed AT THE TRIGGER, once... any subsequent
    wick touch fills it"). Before this fix, LIVE order placement was
    gated behind gate_traveler.advance_waiting_touch()'s own pure-candle
    simulation deciding a touch already happened -- placing the real order
    only after the fact, sometimes minutes after price had already moved
    past the trigger (2026-09-27 13:30-13:40 UTC incident, both live
    accounts' orders canceled with no fill). DRY_RUN is deliberately NOT
    processed here -- its own bookkeeping fill still fires at the
    simulated touch (process_traveler_fill() below), unchanged: the eval
    walk genuinely IS a candle-only simulation, and this function's
    build_hypothetical_traveler_order() call would otherwise stamp a
    DRY_RUN order's entry_fill_price/time from traveler_plan_row.fill_price
    while it's still None at the cross -- wrong for that lineage, though
    harmless for LIVE (which no longer reads fill_price at all, see
    executor_plan_builder.py's own comment on this same change)."""
    accounts = db.query(ExecutorAccount).filter_by(is_active=True, mode="LIVE").all()
    for account in accounts:
        try:
            await _process_traveler_account(db, traveler_plan_row, account)
        except Exception as e:
            print(f"|| EXECUTOR || account {account.id} ({account.label}) failed at cross for "
                  f"traveler_plan {traveler_plan_row.id}: {e}")


async def process_traveler_fill(db: Session, traveler_plan_row: TravelerPlan) -> None:
    """Fires on the candle-simulated WAITING_TOUCH -> FILLED transition.
    2026-09-27: LIVE accounts are now excluded here -- process_traveler_
    cross() above already created and placed their real order at the
    cross. Calling this function for a LIVE account too would be a no-op
    in practice (build_hypothetical_traveler_order()'s own dedup check
    would find the order process_traveler_cross() already created and
    return SKIPPED_ALREADY_IN_TRADE) but excluding it explicitly makes the
    split the actual design, not an accident of a dedup check catching it."""
    accounts = db.query(ExecutorAccount).filter_by(is_active=True).filter(ExecutorAccount.mode != "LIVE").all()
    for account in accounts:
        try:
            await _process_traveler_account(db, traveler_plan_row, account)
        except Exception as e:
            print(f"|| EXECUTOR || account {account.id} ({account.label}) failed for "
                  f"traveler_plan {traveler_plan_row.id}: {e}")


async def process_traveler_rearm_cross(db: Session, traveler_plan_row: TravelerPlan) -> None:
    """2026-10-06 (R1 re-arm, Andy ruling 15:24 CT) -- the re-arm's own
    counterpart to process_traveler_cross() above, fired on the REARM_
    WATCH -> REARM_WAITING_TOUCH transition (traveler_plan_engine.py), the
    re-arm's own confirmed re-cross + tercile-gate pass. Same LIVE-only
    scoping and same reasoning as the primary's own cross-vs-fill split
    (DRY_RUN's own bookkeeping fill stamps at the re-arm's simulated touch,
    process_traveler_rearm_fill() below, not here)."""
    accounts = db.query(ExecutorAccount).filter_by(is_active=True, mode="LIVE").all()
    for account in accounts:
        try:
            await _process_traveler_account(db, traveler_plan_row, account, is_rearm=True)
        except Exception as e:
            print(f"|| EXECUTOR || account {account.id} ({account.label}) failed at re-arm cross for "
                  f"traveler_plan {traveler_plan_row.id}: {e}")


async def process_traveler_rearm_fill(db: Session, traveler_plan_row: TravelerPlan) -> None:
    """2026-10-06 (R1 re-arm) -- fires on the candle-simulated REARM_
    WAITING_TOUCH -> REARM_FILLED transition. Same LIVE-exclusion reasoning
    as process_traveler_fill() above: process_traveler_rearm_cross()
    already created and placed a LIVE account's real re-arm order at the
    re-cross."""
    accounts = db.query(ExecutorAccount).filter_by(is_active=True).filter(ExecutorAccount.mode != "LIVE").all()
    for account in accounts:
        try:
            await _process_traveler_account(db, traveler_plan_row, account, is_rearm=True)
        except Exception as e:
            print(f"|| EXECUTOR || account {account.id} ({account.label}) failed at re-arm fill for "
                  f"traveler_plan {traveler_plan_row.id}: {e}")
