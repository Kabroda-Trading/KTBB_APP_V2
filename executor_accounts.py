# executor_accounts.py
# ==============================================================================
# EXECUTOR ACCOUNTS -- CRUD + safety-gate layer over executor_accounts
# (database.py). Since the 2026-12-05 site strip it serves Core Switch only
# (the Traveler's sizing/risk-state layer and the CME gate were removed).
#
# get_decrypted_credentials() is the ONLY function in this codebase
# permitted to decrypt a stored exchange secret -- never call it from an
# admin route or any HTML-rendering code path. Even if the admin UI were
# compromised, there should be no keys reachable from it (Andy's own
# explicit requirement, Kabroda AI Brain repo AGENT_LOG.md, 2026-09-04).
# ==============================================================================

from __future__ import annotations

import datetime
import json
from typing import Any, Dict, Optional, Tuple

from sqlalchemy.orm import Session

import executor_control
from database import CoreSwitchConfig, ExecutorAccount, ExecutorAuditLog
import executor_crypto


def write_audit(
    db: Session, event_type: str, message: str,
    account_id: Optional[int] = None, trade_plan_id: Optional[int] = None,
    traveler_plan_id: Optional[int] = None,
    executor_order_id: Optional[int] = None, executor_mechanism_test_id: Optional[int] = None,
    actor: Optional[str] = None, detail: Optional[Dict[str, Any]] = None,
) -> None:
    """Public -- the one place any caller (this module, executor_engine.py,
    executor_mechanism_test.py, or main.py's admin routes) writes an
    ExecutorAuditLog row, so no caller ever needs to construct one by
    hand. traveler_plan_id (Phase 2, 2026-09-15): a SEPARATE field from
    trade_plan_id, not an overload of it -- TravelerPlan/TradePlan have
    independent id sequences and could collide on the same integer."""
    db.add(ExecutorAuditLog(
        account_id=account_id, trade_plan_id=trade_plan_id, traveler_plan_id=traveler_plan_id,
        executor_order_id=executor_order_id,
        executor_mechanism_test_id=executor_mechanism_test_id,
        event_type=event_type, actor=actor or "system", message=message,
        detail_json=json.dumps(detail, default=str) if detail else None,
    ))


def create_account(db: Session, user_id: int, label: str, exchange: str = "bitunix", created_by: Optional[str] = None) -> ExecutorAccount:
    account = ExecutorAccount(user_id=user_id, label=label, exchange=exchange, mode="DRY_RUN")
    db.add(account)
    db.flush()  # populate account.id for the audit row below
    write_audit(db, "ACCOUNT_CREATED", f"account '{label}' created for user {user_id}", account_id=account.id, actor=created_by)
    return account



_VALID_MODES = ("DRY_RUN", "LIVE")
LIVE_TRADING_CONFIRM_PHRASE = "CONFIRM ENABLE LIVE TRADING"


def set_account_mode(db: Session, account: ExecutorAccount, new_mode: str, by: str, confirm: Optional[str] = None) -> ExecutorAccount:
    """DRY_RUN -> LIVE requires credentials, a saved Core Switch allocation
    (the only system left that trades -- replaces the Traveler's sizing-
    preset gate removed in the 2026-12-05 strip) and the exact confirm
    phrase, all checked here so no caller can skip them. LIVE -> DRY_RUN is
    unconditional (the safety-decreasing direction never needs friction).
    Every transition is audited as MODE_CHANGED."""
    if new_mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {_VALID_MODES}, got {new_mode!r}")
    old_mode = account.mode
    if new_mode == old_mode:
        return account
    if new_mode == "LIVE":
        if not account.api_key_encrypted or not account.api_secret_encrypted:
            raise ValueError("cannot go LIVE -- no credentials set on this account yet")
        cfg = db.query(CoreSwitchConfig).filter_by(account_id=account.id).first()
        if cfg is None or not cfg.allocation_usd or cfg.allocation_usd <= 0:
            raise ValueError("cannot go LIVE -- save a Core Switch allocation on this account first")
        if confirm != LIVE_TRADING_CONFIRM_PHRASE:
            raise ValueError(f"confirm phrase must be exactly {LIVE_TRADING_CONFIRM_PHRASE!r}")
    account.mode = new_mode
    write_audit(
        db, "MODE_CHANGED", f"account {account.id} mode changed {old_mode} -> {new_mode}",
        account_id=account.id, actor=by, detail={"old_mode": old_mode, "new_mode": new_mode},
    )
    return account


def set_credentials(db: Session, account: ExecutorAccount, api_key: str, api_secret: str, set_by: str) -> None:
    """Encrypts and stores the exchange credentials. Never stores or logs
    plaintext anywhere -- the audit row records THAT a credential was set/
    rotated, never the value."""
    is_rotation = account.api_key_encrypted is not None
    account.api_key_encrypted = executor_crypto.encrypt_secret(api_key)
    account.api_secret_encrypted = executor_crypto.encrypt_secret(api_secret)
    account.credential_set_at = datetime.datetime.utcnow()
    account.credential_set_by = set_by
    write_audit(
        db, "CREDENTIAL_ROTATED" if is_rotation else "CREDENTIAL_SET",
        f"credentials {'rotated' if is_rotation else 'set'} for account {account.id}",
        account_id=account.id, actor=set_by,
    )


def get_decrypted_credentials(account: ExecutorAccount) -> Tuple[Optional[str], Optional[str]]:
    """THE ONLY decrypt entry point in this codebase. Permitted callers:
    executor_engine.py's PAPER/LIVE branch (Stage 2/3), executor_plan_
    builder.py's real-leverage/real-mmr query helpers, executor_
    mechanism_test.py's real order-placing orchestration, main.py's
    read-only test-connection route, and (2026-10-09, Andy's Alt Matrix
    ruling) alt_matrix_portfolio.py's exchange_account_state() /
    alt_matrix_executor.py's own order-placement -- each a deliberate,
    reviewed exception, never anything that renders the decrypted value
    itself back to a browser."""
    if not account.api_key_encrypted or not account.api_secret_encrypted:
        return None, None
    return (
        executor_crypto.decrypt_secret(account.api_key_encrypted),
        executor_crypto.decrypt_secret(account.api_secret_encrypted),
    )


def engage_kill_switch(db: Session, account: ExecutorAccount, reason: str, by: str) -> None:
    account.kill_switch_engaged = True
    account.kill_switch_engaged_at = datetime.datetime.utcnow()
    account.kill_switch_engaged_by = by
    account.kill_switch_reason = reason
    write_audit(db, "KILL_SWITCH_ENGAGED", f"account {account.id} kill switch engaged -- {reason}", account_id=account.id, actor=by)


def release_kill_switch(db: Session, account: ExecutorAccount, by: str) -> None:
    account.kill_switch_engaged = False
    account.kill_switch_engaged_at = None
    account.kill_switch_engaged_by = None
    account.kill_switch_reason = None
    write_audit(db, "KILL_SWITCH_RELEASED", f"account {account.id} kill switch released", account_id=account.id, actor=by)


def deactivate_account(db: Session, account: ExecutorAccount, by: str) -> None:
    """Soft-delete: is_account_tradeable() already checks is_active before
    even the kill switch (see that function above), so this alone makes
    the account permanently untradeable -- reversible, keeps the row and
    any order history intact, unlike a real DELETE. 2026-09-26, Andy's own
    request for a way to remove an account he set up and no longer wants
    from his view without destroying its history."""
    account.is_active = False
    write_audit(db, "ACCOUNT_DEACTIVATED", f"account {account.id} deactivated", account_id=account.id, actor=by)


def reactivate_account(db: Session, account: ExecutorAccount, by: str) -> None:
    account.is_active = True
    write_audit(db, "ACCOUNT_REACTIVATED", f"account {account.id} reactivated", account_id=account.id, actor=by)


def is_account_tradeable(db: Session, account: ExecutorAccount, include_global: bool = True) -> Tuple[bool, str]:
    """ANDs account-level active/kill-switch state with the GLOBAL kill
    switch. Fails CLOSED (not tradeable) on any error -- modeled directly
    on session_monitor.py's _is_notification_enabled(): uncertain state
    never permits an action with real consequences.

    include_global=False skips the GLOBAL switch only (the account's own
    switch and is_active still apply)."""
    try:
        if include_global and executor_control.is_global_kill_switch_engaged(db):
            return False, "global kill switch is engaged"
        if not account.is_active:
            return False, f"account {account.id} is inactive"
        if account.kill_switch_engaged:
            return False, f"account {account.id} kill switch is engaged -- {account.kill_switch_reason or 'no reason given'}"
        return True, "account is tradeable"
    except Exception as e:
        return False, f"error checking tradeability, failing closed: {e}"
