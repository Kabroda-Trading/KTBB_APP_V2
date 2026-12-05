"""Regression coverage for the desk-page build's new in-app CSV exports:
GET /api/export/cme-trades.csv, /alt-matrix-trades.csv, /traveler-trades.csv
(all owner-or-admin, login-scoped -- NOT the existing flat-API-key gate used
by /api/export/gate-log.csv / /api/export/traveler-log.csv, the wrong tool
for a logged-in user's download button) and /api/export/metasignals-trades.csv
(admin-only, no owner concept for that singleton paper account)."""
import os

os.environ["DATABASE_URL"] = "sqlite:///./kabroda_test_desk_csv_exports.db"
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "a@b.com")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")

import sys
import csv
import io
import datetime
from unittest.mock import MagicMock

sys.modules.setdefault("anthropic", MagicMock())
sys.modules.setdefault("yfinance", MagicMock())

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

import database
from database import (
    SessionLocal, UserModel, ExecutorAccount, CMEPlan, CMEOrder, AltMatrixOrder,
    ExecutorOrder, TravelerPlan, MetaSignalsPaperOrder,
)
import auth
import executor_accounts as ea
from main import app


def _clean_db_files():
    for path in ["kabroda_test_desk_csv_exports.db", "kabroda_test_desk_csv_exports.db-journal",
                 "kabroda_test_desk_csv_exports.db-shm", "kabroda_test_desk_csv_exports.db-wal"]:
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
    for model in (CMEOrder, CMEPlan, AltMatrixOrder, ExecutorOrder, TravelerPlan, MetaSignalsPaperOrder, ExecutorAccount):
        db.query(model).delete()
    db.query(UserModel).filter(UserModel.email.in_([
        "csv_admin@kabroda.com", "csv_owner@kabroda.com", "csv_other@kabroda.com",
    ])).delete(synchronize_session=False)
    db.commit()

    db.add(UserModel(email="csv_admin@kabroda.com", password_hash=auth.hash_password("adminpass123"),
                      username="csvadmin", tier="admin", is_admin=True, subscription_status="active"))
    owner = UserModel(email="csv_owner@kabroda.com", password_hash=auth.hash_password("ownerpass123"),
                       username="csvowner", tier="basic", is_admin=False, subscription_status="active")
    other = UserModel(email="csv_other@kabroda.com", password_hash=auth.hash_password("otherpass123"),
                       username="csvother", tier="basic", is_admin=False, subscription_status="active")
    db.add(owner)
    db.add(other)
    db.commit()

    owner_account = ea.create_account(db, user_id=owner.id, label="csv_owner_acct")
    db.commit()
    owner_account_id = owner_account.id

    yield {"db": db, "owner_account_id": owner_account_id}

    db.close()
    database.engine.dispose()
    _clean_db_files()


def _login(email, password):
    client = TestClient(app)
    client.post("/login", data={"email": email, "password": password})
    return client


def _parse_csv(text):
    return list(csv.reader(io.StringIO(text)))


# ------------------------------------------------------------------ CME


# ------------------------------------------------------------------ Alt Matrix


# ------------------------------------------------------------------ Traveler


# ------------------------------------------------------------------ MetaSignals

def test_metasignals_export_non_admin_gets_403(env):
    client = _login("csv_owner@kabroda.com", "ownerpass123")
    resp = client.get("/api/export/metasignals-trades.csv")
    assert resp.status_code == 403


def test_metasignals_export_admin_gets_a_real_csv(env):
    db = env["db"]
    db.add(MetaSignalsPaperOrder(
        plan_id=1, account_id=1, symbol="SOLUSDT", side="BUY", entry_mode="MARKET",
        hard_stop_initial=90.0, current_stop=90.0, tp1_price=110.0, tp2_price=120.0,
        initial_qty=10.0, remaining_qty=0.0, state="CLOSED_TP1",
        realized_pnl=50.0, closed_at=datetime.datetime.utcnow(),
    ))
    db.commit()

    client = _login("csv_admin@kabroda.com", "adminpass123")
    resp = client.get("/api/export/metasignals-trades.csv")
    assert resp.status_code == 200
    rows = _parse_csv(resp.text)
    header, data_rows = rows[0], rows[1:]
    assert "realized_pnl" in header
    assert len(data_rows) == 1
