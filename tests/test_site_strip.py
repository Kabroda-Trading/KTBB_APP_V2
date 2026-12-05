"""Smoke test of the stripped site (2026-12-05, Andy: "take everything out
except the meta signal alerts; no CME"). What stays: MetaSignals alerts,
Core Switch, login/users/admin, executor accounts, the Brain read-only API.
Everything else must be gone (404), and the kept pages must render."""
import os
import sys
from unittest.mock import MagicMock

os.environ["DATABASE_URL"] = "sqlite:///./kabroda_test_site_strip.db"
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "a@b.com")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")
sys.modules.setdefault("anthropic", MagicMock())
sys.modules.setdefault("yfinance", MagicMock())
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import glob

import pytest
from fastapi.testclient import TestClient

import auth
import database
from database import SessionLocal, UserModel

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

REMOVED_ROUTES = [
    ("get", "/suite/dashboard"), ("get", "/suite/gravity-map"), ("get", "/suite/radar"), ("get", "/suite/lti"),
    ("get", "/traveler-desk"), ("get", "/cme-desk"), ("get", "/alt-matrix-desk"), ("get", "/indicators"),
    ("get", "/api/radar/traveler-snapshot"), ("get", "/api/radar/cme-snapshot"), ("get", "/api/radar/alt-matrix-snapshot"),
    ("get", "/api/gravity/scan"), ("get", "/api/dashboard/overview"), ("get", "/api/v1/system/state"),
    ("get", "/api/admin/cme-status"), ("get", "/api/admin/traveler-plan-status"), ("get", "/api/executor/orders"),
    ("get", "/api/executor/accounts/1/cme-config"), ("get", "/api/executor/accounts/1/alt-matrix-config"),
    ("get", "/api/executor/accounts/1/sizing-policy"), ("get", "/api/executor/accounts/1/risk-state"),
    ("post", "/api/tradovate/flatten_all"), ("get", "/api/export/cme-trades.csv"), ("get", "/api/export/traveler-trades.csv"),
    ("get", "/api/brain/v1/cme/orders"), ("get", "/api/brain/v1/market/bars"),
]


@pytest.fixture
def client():
    database.init_db()
    from main import app
    db = SessionLocal()
    for email, admin in (("strip_admin@kabroda.com", True), ("strip_user@kabroda.com", False)):
        db.query(UserModel).filter(UserModel.email == email).delete()
        db.add(UserModel(email=email, password_hash=auth.hash_password("pass12345"), username=email.split("@")[0],
                         tier="basic", is_admin=admin, subscription_status="active"))
    db.commit()
    yield TestClient(app)
    for email in ("strip_admin@kabroda.com", "strip_user@kabroda.com"):
        db.query(UserModel).filter(UserModel.email == email).delete()
    db.commit()
    db.close()


def _login(c, email):
    c.post("/login", data={"email": email, "password": "pass12345"})
    return c


@pytest.mark.parametrize("method,path", REMOVED_ROUTES)
def test_removed_routes_are_gone(client, method, path):
    _login(client, "strip_admin@kabroda.com")
    assert getattr(client, method)(path).status_code == 404


def test_removed_modules_are_gone():
    left = {os.path.basename(p) for p in glob.glob(os.path.join(ROOT, "*.py"))}
    for prefix in ("cme_", "alt_matrix_", "traveler_", "gravity_", "gate_traveler", "battlebox_pipeline",
                   "executor_engine", "executor_plan_builder", "executor_live_e1_engine", "mgmt_e1_stack"):
        assert not [f for f in left if f.startswith(prefix)], prefix


def test_health_is_public(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "OK"


def test_home_sends_logged_out_to_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_home_sends_admin_to_metasignals_and_user_to_accounts(client):
    r = _login(client, "strip_admin@kabroda.com").get("/", follow_redirects=False)
    assert r.headers["location"] == "/admin/metasignals"
    c2 = TestClient(client.app)
    r = _login(c2, "strip_user@kabroda.com").get("/", follow_redirects=False)
    assert r.headers["location"] == "/admin/executor"


def test_metasignals_desk_admin_only(client):
    assert _login(client, "strip_admin@kabroda.com").get("/admin/metasignals").status_code == 200
    c2 = TestClient(client.app)
    assert _login(c2, "strip_user@kabroda.com").get("/admin/metasignals").status_code == 403


def test_metasignals_public_feeds_still_answer(client):
    assert client.get("/api/metasignals/snapshot").status_code == 200
    assert client.get("/api/metasignals/audit").status_code == 200


def test_accounts_page_renders_with_core_switch_and_no_removed_steps(client):
    html = _login(client, "strip_admin@kabroda.com").get("/admin/executor").text
    assert "Core Switch (BTC long-term, daily)" in html and "Go Live" in html
    for gone in ("Sizing Policy", "Strategy Profile", "Alt Matrix", "CME", "Tradovate", "TRAVELER DESK"):
        assert gone not in html, gone


def test_nav_has_only_kept_pages(client):
    html = _login(client, "strip_admin@kabroda.com").get("/admin/executor").text
    nav = html[html.index('<nav class="navbar">'):html.index("</nav>")]
    for href in ("/suite/", "/traveler-desk", "/cme-desk", "/alt-matrix-desk", "/indicators"):
        assert href not in nav, href
    for href in ("/admin/executor", "/admin/metasignals", "/admin", "/account"):
        assert f'href="{href}"' in nav, href


def test_account_and_admin_pages_render(client):
    c = _login(client, "strip_admin@kabroda.com")
    assert c.get("/account").status_code == 200
    assert c.get("/admin").status_code == 200


def test_login_lands_on_home_not_a_removed_page(client):
    r = client.post("/login", data={"email": "strip_admin@kabroda.com", "password": "pass12345"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_login_page_renders(client):
    assert client.get("/login").status_code == 200
