"""KB Alerts (2026-12-05, Andy): TradingView webhook -> saved row -> one Telegram message -> /alerts page.
Guarantees under test: token required and fail-closed; the body is saved as sent; KB JSON and plain text both parse;
the phone message goes through notify's Telegram sender; the list and page are admin-only."""
import os
import sys

os.environ["DATABASE_URL"] = "sqlite:///./kabroda_test_kb_alerts.db"
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "a@b.com")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import json

import pytest
from fastapi.testclient import TestClient

import auth
import database
import kb_alerts
import notify
from database import KbAlert, SessionLocal, UserModel

TOKEN = "test-kb-token-123"
KB_MSG = {"kb": 1, "setup": "NM1", "side": "short", "symbol": "BTCUSDT.P", "tf": "15",
          "price": 54038.5, "stop": 54879.98, "target": 51514.0}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv(kb_alerts.ENV_TOKEN, TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999")
    monkeypatch.delenv("KB_ALERTS_TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("KB_ALERTS_TELEGRAM", raising=False)
    sent = []
    monkeypatch.setattr(notify, "_send_telegram_raw", lambda chat_id, text: sent.append((chat_id, text)) or True)
    database.init_db()
    from main import app
    db = SessionLocal()
    db.query(KbAlert).delete()
    for email, admin in (("kb_admin@kabroda.com", True), ("kb_user@kabroda.com", False)):
        db.query(UserModel).filter(UserModel.email == email).delete()
        db.add(UserModel(email=email, password_hash=auth.hash_password("pass12345"), username=email.split("@")[0],
                         tier="basic", is_admin=admin, subscription_status="active"))
    db.commit()
    c = TestClient(app)
    c.sent = sent
    yield c
    db.query(KbAlert).delete()
    for email in ("kb_admin@kabroda.com", "kb_user@kabroda.com"):
        db.query(UserModel).filter(UserModel.email == email).delete()
    db.commit()
    db.close()


def _login(c, email):
    c.post("/login", data={"email": email, "password": "pass12345"})
    return c


def _rows():
    db = SessionLocal()
    try:
        return db.query(KbAlert).order_by(KbAlert.id).all()
    finally:
        db.close()


def test_wrong_token_rejected_and_nothing_saved(client):
    r = client.post("/api/kb/alerts/in/wrong", content=json.dumps(KB_MSG))
    assert r.status_code == 403
    assert _rows() == []
    assert client.sent == []


def test_fails_closed_when_token_unset(client, monkeypatch):
    monkeypatch.delenv(kb_alerts.ENV_TOKEN, raising=False)
    r = client.post(f"/api/kb/alerts/in/{TOKEN}", content="hello")
    assert r.status_code == 503
    assert _rows() == []


def test_kb_json_saved_parsed_and_sent(client):
    body = json.dumps(KB_MSG)
    r = client.post(f"/api/kb/alerts/in/{TOKEN}", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 200 and r.json()["ok"]
    rows = _rows()
    assert len(rows) == 1
    a = rows[0]
    assert a.raw == body
    assert (a.kind, a.setup, a.side, a.symbol, a.timeframe) == ("kb", "NM1", "short", "BTCUSDT.P", "15")
    assert (a.price, a.stop, a.target) == (54038.5, 54879.98, 51514.0)
    assert a.telegram_sent is True
    assert len(client.sent) == 1
    chat, text = client.sent[0]
    assert chat == "999"
    assert text.splitlines()[0] == "KB NM1 SHORT · BTCUSDT.P 15m"
    assert "Stop 54,880.0" in text and "3R 51,514.0" in text
    assert "Candidate, not passed" in text
    assert f"/alerts?id={a.id}" in text


def test_plain_text_alert_kept_as_sent(client):
    body = "ETH crossed 3,000 · arrow ↑\nsecond line\nAlert 1/3 today."
    r = client.post(f"/api/kb/alerts/in/{TOKEN}", content=body.encode("utf-8"), headers={"Content-Type": "text/plain"})
    assert r.status_code == 200
    a = _rows()[0]
    assert a.kind == "text" and a.setup is None and a.raw == body
    assert a.title == "ETH crossed 3,000 · arrow ↑"
    assert client.sent[0][1].startswith("Alert\n" + body)


def test_text_naming_a_setup_gets_its_card(client):
    client.post(f"/api/kb/alerts/in/{TOKEN}", content="KB Setup Board: NM2 15m Bollinger breakout")
    assert _rows()[0].setup == "NM2"
    assert kb_alerts.parse("RSI crossed 70")["setup"] is None
    assert kb_alerts.parse("range spike on BTC")["setup"] == "RS"


def test_body_too_large(client):
    r = client.post(f"/api/kb/alerts/in/{TOKEN}", content="x" * (kb_alerts.MAX_BODY + 1))
    assert r.status_code == 413
    assert _rows() == []


def test_telegram_can_be_switched_off(client, monkeypatch):
    monkeypatch.setenv("KB_ALERTS_TELEGRAM", "0")
    client.post(f"/api/kb/alerts/in/{TOKEN}", content="hello")
    assert client.sent == []
    assert _rows()[0].telegram_sent is False


def test_list_and_page_admin_only(client):
    client.post(f"/api/kb/alerts/in/{TOKEN}", content=json.dumps(KB_MSG))
    assert client.get("/api/kb/alerts").status_code == 403
    r = client.get("/alerts", follow_redirects=False)
    assert r.status_code == 303
    _login(client, "kb_user@kabroda.com")
    assert client.get("/api/kb/alerts").status_code == 403
    assert client.get("/alerts").status_code == 403


def test_admin_sees_list_and_page(client):
    client.post(f"/api/kb/alerts/in/{TOKEN}", content=json.dumps(KB_MSG))
    client.post(f"/api/kb/alerts/in/{TOKEN}", content="second alert")
    _login(client, "kb_admin@kabroda.com")
    j = client.get("/api/kb/alerts").json()
    assert [a["kind"] for a in j["alerts"]] == ["text", "kb"]  # newest first
    first_id = j["alerts"][1]["id"]
    j2 = client.get(f"/api/kb/alerts?after_id={first_id}").json()
    assert len(j2["alerts"]) == 1 and j2["alerts"][0]["raw"] == "second alert"
    page = client.get("/alerts")
    assert page.status_code == 200
    assert "ALERTS" in page.text and "Range spike" in page.text and "Candidate, not passed" in page.text


def test_cards_say_not_passed():
    for code, card in kb_alerts.CARDS.items():
        assert "pass" in card["status"].lower(), code
        assert card["what"] and card["levels"] and card["record"]


def test_extra_cards_file(tmp_path, monkeypatch):
    f = tmp_path / "cards.json"
    f.write_text(json.dumps([
        {"code": "peachy_ct", "match": r"·\s*CT\s*[↑↓]", "name": "Counter-trend mark", "what": "w", "levels": "l",
         "record": "r", "status": "Below A+"},
        {"code": "BAD", "match": "(", "name": "n", "what": "w", "levels": "l", "record": "r", "status": "s"},
        {"code": "NM1", "match": "x", "name": "n", "what": "w", "levels": "l", "record": "r", "status": "s"},
        {"code": "MISSING", "match": "x"},
    ]), encoding="utf-8")
    extra = kb_alerts.load_extra_cards(str(f))
    assert [c for c, _, _ in extra] == ["PEACHY_CT"]  # bad regex, built-in code and missing fields skipped
    monkeypatch.setattr(kb_alerts, "_EXTRA", extra)
    assert kb_alerts.parse("MNQ1! 09:45 CT · CT ↑ below A+ · 4H bullish")["setup"] == "PEACHY_CT"
    assert "PEACHY_CT" in kb_alerts.all_cards() and "NM1" in kb_alerts.all_cards()
    a = dict(kind="text", setup="PEACHY_CT", raw="MNQ1! 09:45 CT · CT ↑ below A+")
    assert kb_alerts.telegram_text(a, "L").startswith("Alert · Counter-trend mark\n")


def test_no_extra_cards_file_is_fine(tmp_path):
    assert kb_alerts.load_extra_cards(str(tmp_path / "none.json")) == []


def test_shipped_peachyscan_cards_attach(client):
    """kb_alert_cards.json ships with the PeachyScan cards written by Andy's other project (2026-12-05)."""
    assert len(kb_alerts._EXTRA) >= 12
    body = "MNQ1! 09:45 CT · CT ↑ below A+ · 4H bullish\nThrough a level\nAlert 1/3 today."
    client.post(f"/api/kb/alerts/in/{TOKEN}", content=body.encode("utf-8"))
    assert _rows()[0].setup == "PEACHY_CT"
    assert client.sent[0][1].startswith("Alert · Continuation (below A+)\n")
