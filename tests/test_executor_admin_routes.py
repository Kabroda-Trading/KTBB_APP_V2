"""
Regression coverage for /api/executor/* admin routes -- TestClient-based,
same style as tests/test_notify_trade_plan_endpoint.py.
"""
import os

os.environ["DATABASE_URL"] = "sqlite:///./kabroda_test_executor_admin_routes.db"
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "a@b.com")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")

import sys
from unittest.mock import MagicMock

sys.modules.setdefault("anthropic", MagicMock())
sys.modules.setdefault("yfinance", MagicMock())

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import database
from database import (
    SessionLocal, UserModel, ExecutorAccount, ExecutorRiskState, ExecutorOrder,
    ExecutorAuditLog, ExecutorGlobalConfig, ExecutorMechanismTest, ExecutorSizingPolicy,
    CMEConfig,
)
import auth
import executor_accounts as ea
import executor_control as ec
import executor_bitunix_client as ebc
from main import app, _CONFIRM_ENABLE_LIVE_ORDERS


def _clean_db_files():
    for path in ["kabroda_test_executor_admin_routes.db", "kabroda_test_executor_admin_routes.db-journal",
                 "kabroda_test_executor_admin_routes.db-shm", "kabroda_test_executor_admin_routes.db-wal"]:
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("EXECUTOR_CREDENTIAL_KEY", Fernet.generate_key().decode("utf-8"))
    _clean_db_files()
    database.init_db()
    db = SessionLocal()
    for model in (ExecutorOrder, ExecutorAuditLog, ExecutorRiskState, ExecutorSizingPolicy, CMEConfig, ExecutorAccount, ExecutorGlobalConfig, ExecutorMechanismTest):
        db.query(model).delete()
    db.query(UserModel).filter(UserModel.email.in_([
        "exec_admin@kabroda.com", "exec_owner@kabroda.com", "exec_other@kabroda.com",
    ])).delete(synchronize_session=False)
    db.commit()

    db.add(UserModel(email="exec_admin@kabroda.com", password_hash=auth.hash_password("adminpass123"),
                      username="execadmin", tier="admin", is_admin=True, subscription_status="active"))
    owner = UserModel(email="exec_owner@kabroda.com", password_hash=auth.hash_password("ownerpass123"),
                       username="execowner", tier="basic", is_admin=False, subscription_status="active")
    other = UserModel(email="exec_other@kabroda.com", password_hash=auth.hash_password("otherpass123"),
                       username="execother", tier="basic", is_admin=False, subscription_status="active")
    db.add(owner)
    db.add(other)
    db.commit()
    owner_id, other_id = owner.id, other.id

    account = ea.create_account(db, user_id=owner_id, label="owner_bitunix")
    db.commit()
    account_id = account.id

    yield {"account_id": account_id, "owner_id": owner_id, "other_id": other_id, "db": db}

    db.close()
    database.engine.dispose()
    _clean_db_files()


def _login(email, password):
    client = TestClient(app)
    client.post("/login", data={"email": email, "password": password})
    return client


# ------------------------------------------------------------------ authorization

def test_owner_sees_only_their_own_account(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.get("/api/executor/accounts")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert [a["id"] for a in body["accounts"]] == [env["account_id"]]


def test_admin_no_longer_sees_other_users_accounts_in_list(env):
    # 2026-09-05: deliberate change, Andy's own explicit request -- each
    # real user runs an independent real exchange account, and admin
    # seeing everyone's mixed together by default risked confusing/
    # misclicking on the wrong one's real money. Admin gets NO listing
    # bypass anymore; only the owner sees their own account here.
    client = _login("exec_admin@kabroda.com", "adminpass123")
    resp = client.get("/api/executor/accounts")
    assert resp.status_code == 200
    body = resp.json()
    assert env["account_id"] not in [a["id"] for a in body["accounts"]]


def test_admin_no_longer_sees_other_users_audit_log_without_explicit_account_id(env):
    client = _login("exec_admin@kabroda.com", "adminpass123")
    audit_resp = client.get("/api/executor/audit-log")
    assert audit_resp.status_code == 200
    assert all(r["account_id"] != env["account_id"] for r in audit_resp.json()["audit_log"])


def test_admin_cannot_act_on_another_users_account_by_id(env):
    # 2026-09-07: Andy's explicit instruction (full mutual isolation between
    # real users running real money on this system, e.g. himself and
    # "Gross Monkey") -- "I don't care about his stuff... he doesn't care
    # about mine." This replaces the old emergency-intervention bypass:
    # _executor_owner_or_admin() no longer has an unconditional is_admin
    # branch, so admin gets 403 here exactly like any other non-owner would.
    client = _login("exec_admin@kabroda.com", "adminpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/kill-switch", json={"reason": "admin intervention test"})
    assert resp.status_code == 403

    resp = client.get(f"/api/executor/accounts/{env['account_id']}/core-switch-config")
    assert resp.status_code == 403


def test_non_owner_non_admin_gets_403_on_credentials(env):
    client = _login("exec_other@kabroda.com", "otherpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/credentials",
                        json={"api_key": "k", "api_secret": "s"})
    assert resp.status_code == 403


# ------------------------------------------------------------------ test-connection (real, read-only Bitunix call -- monkeypatched here)

def test_connection_test_requires_credentials_first(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/test-connection")
    assert resp.status_code == 400
    assert "credentials" in resp.json()["error"].lower()


def test_connection_test_non_owner_gets_403(env):
    client = _login("exec_other@kabroda.com", "otherpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/test-connection")
    assert resp.status_code == 403


def _patch_verify_auth_reads(monkeypatch, executor_bitunix_client, get_balance=None, get_leverage=None, get_pairs=None):
    """Shared helper: monkeypatch all three verify-auth read calls at
    once, each with its own configurable fake (default: a plausible
    success payload)."""
    async def default_get_balance(self, margin_coin="USDT"):
        return {"marginCoin": "USDT", "available": "1234.56", "margin": "0"}

    async def default_get_leverage(self, symbol, margin_coin="USDT"):
        return {"symbol": symbol, "leverage": 10, "marginMode": "ISOLATION"}

    async def default_get_pairs(self, symbols=None):
        return {"symbol": "BTCUSDT", "minTradeVolume": "0.0001"}

    monkeypatch.setattr(executor_bitunix_client.BitunixClient, "get_balance", get_balance or default_get_balance)
    monkeypatch.setattr(executor_bitunix_client.BitunixClient, "get_leverage_and_margin_mode", get_leverage or default_get_leverage)
    monkeypatch.setattr(executor_bitunix_client.BitunixClient, "get_trading_pairs", get_pairs or default_get_pairs)


def test_connection_test_success_never_places_an_order(env, monkeypatch):
    import executor_bitunix_client
    called = {"place_order": 0}

    async def fake_place_order(self, *a, **k):
        called["place_order"] += 1
        raise AssertionError("place_order must never be called by verify-auth")

    _patch_verify_auth_reads(monkeypatch, executor_bitunix_client)
    monkeypatch.setattr(executor_bitunix_client.BitunixClient, "place_order", fake_place_order)

    client = _login("exec_owner@kabroda.com", "ownerpass123")
    client.post(f"/api/executor/accounts/{env['account_id']}/credentials",
                json={"api_key": "real-key", "api_secret": "real-secret"})

    resp = client.post(f"/api/executor/accounts/{env['account_id']}/test-connection")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["checks"]["get_balance"]["ok"] is True
    assert body["checks"]["get_balance"]["response"]["available"] == "1234.56"
    assert body["checks"]["get_leverage_and_margin_mode"]["response"]["marginMode"] == "ISOLATION"
    assert body["checks"]["get_trading_pairs"]["response"]["minTradeVolume"] == "0.0001"
    assert called["place_order"] == 0


def test_connection_test_failure_reports_error_not_500(env, monkeypatch):
    import executor_bitunix_client

    async def fake_get_balance_fails(self, margin_coin="USDT"):
        raise RuntimeError("simulated network/auth failure")

    _patch_verify_auth_reads(monkeypatch, executor_bitunix_client, get_balance=fake_get_balance_fails)

    client = _login("exec_owner@kabroda.com", "ownerpass123")
    client.post(f"/api/executor/accounts/{env['account_id']}/credentials",
                json={"api_key": "real-key", "api_secret": "real-secret"})

    resp = client.post(f"/api/executor/accounts/{env['account_id']}/test-connection")
    assert resp.status_code == 200  # the route itself succeeds -- the failure is reported per-check
    body = resp.json()
    assert body["ok"] is False  # overall verify-auth fails since one check failed
    assert body["checks"]["get_balance"]["ok"] is False
    assert "simulated network/auth failure" in body["checks"]["get_balance"]["error"]
    # the OTHER two checks still ran and are reported independently -- one
    # failing endpoint doesn't hide whether the rest of the signing chain works
    assert body["checks"]["get_leverage_and_margin_mode"]["ok"] is True
    assert body["checks"]["get_trading_pairs"]["ok"] is True


def test_non_owner_non_admin_gets_403_on_kill_switch(env):
    client = _login("exec_other@kabroda.com", "otherpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/kill-switch", json={"reason": "test"})
    assert resp.status_code == 403


def test_owner_can_engage_their_own_kill_switch(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/kill-switch", json={"reason": "testing"})
    assert resp.status_code == 200
    assert resp.json()["account"]["kill_switch_engaged"] is True


def test_non_owner_non_admin_gets_403_on_deactivate(env):
    client = _login("exec_other@kabroda.com", "otherpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/deactivate")
    assert resp.status_code == 403


def test_owner_can_deactivate_and_reactivate_their_own_account(env):
    # 2026-09-26, Andy's own request -- a reversible way to remove an
    # account he set up and no longer wants from his view. is_active is
    # already load-bearing (executor_accounts.is_account_tradeable() checks
    # it before even the kill switch), so this proves the route wires up
    # correctly, not that is_active itself works (already covered by
    # tests/test_executor_accounts.py).
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/deactivate")
    assert resp.status_code == 200
    assert resp.json()["account"]["is_active"] is False

    db = SessionLocal()
    try:
        account = db.query(ExecutorAccount).filter_by(id=env["account_id"]).first()
        tradeable, reason = ea.is_account_tradeable(db, account)
        assert tradeable is False
        assert "inactive" in reason
    finally:
        db.close()

    resp = client.post(f"/api/executor/accounts/{env['account_id']}/reactivate")
    assert resp.status_code == 200
    assert resp.json()["account"]["is_active"] is True


def test_deactivate_404s_on_a_nonexistent_account(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post("/api/executor/accounts/999999/deactivate")
    assert resp.status_code == 404


def test_any_logged_in_user_can_self_service_create_their_own_account(env):
    # 2026-09-07, Andy's explicit ask -- "Gross Monkey" should be able to
    # walk in and link up his own exchange account the same way Andy did,
    # without needing an admin to create it for him first.
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post("/api/executor/accounts", json={"label": "second_account"})
    assert resp.status_code == 200
    assert resp.json()["account"]["user_id"] == env["owner_id"]


def test_non_admin_cannot_create_an_account_for_someone_else(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post("/api/executor/accounts", json={"user_id": env["other_id"], "label": "not yours"})
    assert resp.status_code == 403


def test_admin_can_still_create_an_account_on_behalf_of_another_user(env):
    admin_client = _login("exec_admin@kabroda.com", "adminpass123")
    resp = admin_client.post("/api/executor/accounts", json={"user_id": env["owner_id"], "label": "second_account"})
    assert resp.status_code == 200
    assert resp.json()["account"]["user_id"] == env["owner_id"]


def test_only_admin_can_engage_global_kill_switch(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post("/api/executor/global-kill-switch", json={"reason": "test"})
    assert resp.status_code == 403


# ------------------------------------------------------------------ strategy profile (Phase 2 Ruling A, 2026-09-15 22:10 CT)


# ------------------------------------------------------------------ sizing_confirmed (P0-2, CC_WORK_ORDER_LIVE_DAY_2026-09-19.md)
# account 11 (dawson_bitu) is a real, live example: still steady_grow
# since its 09-06 init, silently blocking every real order it would
# otherwise place (executor_engine.py's own LIVE-mode gate), with nothing
# in the UI ever telling Andy this is why -- this field/badge fixes that.


# ------------------------------------------------------------------ sizing_confirmed on a Tradovate/CME account (page-audit finding, 2026-11-11)
# A Tradovate account has no sizing policy at all -- sizing_confirmed used
# to always read the crypto preset (always None/untouched for a CME
# account), so the "SIZING NOT CONFIRMED" badge showed permanently
# regardless of real CMEConfig state. Must read CMEConfig instead.


# ------------------------------------------------------------------ assumed balance (CC_WORK_ORDER_ASSUMED_BALANCE.md, 2026-09-16)


# ------------------------------------------------------------------ credential handling never echoes the secret

def test_credential_set_response_never_contains_the_secret(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post(f"/api/executor/accounts/{env['account_id']}/credentials",
                        json={"api_key": "super-secret-key-abc123", "api_secret": "super-secret-value-xyz789"})
    assert resp.status_code == 200
    body_text = resp.text
    assert "super-secret-key-abc123" not in body_text
    assert "super-secret-value-xyz789" not in body_text

    # And the account listing never leaks it either.
    list_resp = client.get("/api/executor/accounts")
    assert "super-secret-key-abc123" not in list_resp.text
    assert "super-secret-value-xyz789" not in list_resp.text
    account = next(a for a in list_resp.json()["accounts"] if a["id"] == env["account_id"])
    assert account["has_credentials"] is True


# ------------------------------------------------------------------ kill-switch toggle reflected in a subsequent dry run


# ------------------------------------------------------------------ risk-state editing


# ------------------------------------------------------------------ sizing policy wizard (2026-09-05)


# ------------------------------------------------------------------ page rendering (the create-account form)

def test_admin_page_renders_create_account_form_with_user_picker(env):
    # 2026-09-05: the page shipped with the POST /api/executor/accounts
    # route wired but no actual button/form to call it -- caught live by
    # Andy after deploy. This locks in that the form (and its user
    # dropdown, admin-only) actually renders.
    client = _login("exec_admin@kabroda.com", "adminpass123")
    resp = client.get("/admin/executor")
    assert resp.status_code == 200
    assert "CREATE ACCOUNT" in resp.text
    assert "newAccountUserId" in resp.text
    assert f"#{env['owner_id']}" in resp.text  # the owner user appears in the picker


def test_owner_page_renders_create_account_form_without_a_user_picker(env):
    # 2026-09-07: the create-account form is now self-service and visible
    # to every logged-in user (a non-admin owner needs it too, to set up
    # their own account) -- but only an admin sees the "pick a user"
    # dropdown, since a non-admin can only ever create for themselves.
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.get("/admin/executor")
    assert resp.status_code == 200
    assert "CREATE ACCOUNT" in resp.text
    assert 'id="newAccountUserId"' not in resp.text

    admin_client = _login("exec_admin@kabroda.com", "adminpass123")
    admin_resp = admin_client.get("/admin/executor")
    assert admin_resp.status_code == 200
    assert 'id="newAccountUserId"' in admin_resp.text


# ------------------------------------------------------------------ live orders global gate (Stage 2, 2026-09-05)

def test_global_config_defaults_to_both_flags_false(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.get("/api/executor/global-config")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"ok": True, "global_kill_switch_engaged": False, "live_orders_enabled": False}


def test_non_admin_cannot_enable_live_orders(env):
    client = _login("exec_owner@kabroda.com", "ownerpass123")
    resp = client.post("/api/executor/live-orders/enable", json={"reason": "testing", "confirm": _CONFIRM_ENABLE_LIVE_ORDERS})
    assert resp.status_code == 403


def test_enable_live_orders_wrong_confirm_phrase_returns_400(env):
    client = _login("exec_admin@kabroda.com", "adminpass123")
    resp = client.post("/api/executor/live-orders/enable", json={"reason": "testing", "confirm": "nope"})
    assert resp.status_code == 400
    assert client.get("/api/executor/global-config").json()["live_orders_enabled"] is False


def test_admin_enable_then_disable_live_orders_reflected_in_global_config_and_audit_log(env):
    client = _login("exec_admin@kabroda.com", "adminpass123")
    resp = client.post("/api/executor/live-orders/enable", json={"reason": "tiny order test", "confirm": _CONFIRM_ENABLE_LIVE_ORDERS})
    assert resp.status_code == 200
    assert client.get("/api/executor/global-config").json()["live_orders_enabled"] is True

    resp = client.post("/api/executor/live-orders/disable")
    assert resp.status_code == 200
    assert client.get("/api/executor/global-config").json()["live_orders_enabled"] is False

    audit = client.get("/api/executor/audit-log").json()["audit_log"]
    event_types = [r["event_type"] for r in audit]
    assert "LIVE_ORDERS_ENABLED" in event_types
    assert "LIVE_ORDERS_DISABLED" in event_types


# All "tiny order mechanism test" coverage (test_tiny_test_*/test_place_
# resting_t1_limit_*/test_check_resting_t1_limit_status_*/test_cancel_
# resting_t1_limit_*/test_full_ladder_*, 12 tests) removed 2026-09-23
# (V2 Crown retirement, Andy's ruling: retire
# executor_mechanism_test.py alongside V2) -- their backing routes are
# gone from main.py in the same pass. See tests/test_executor_mechanism_
# test.py's own removal (that whole file is deleted) for the unit-level
# coverage of the module itself.
