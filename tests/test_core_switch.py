"""Core Switch (the long-term BTC track) -- signal parity with the Kabroda AI
Brain's tested rule, every engine branch (DRY_RUN and LIVE with a fake
exchange), the LIVE gate, and the config route.
Spec: Brain repo ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md section 7 step 2."""
import asyncio
import csv
import datetime
import os
import sys

os.environ["DATABASE_URL"] = "sqlite:///./kabroda_test_core_switch.db"
os.environ.setdefault("SESSION_SECRET", "test-secret")
os.environ.setdefault("ADMIN_EMAIL", "a@b.com")
os.environ.setdefault("ADMIN_PASSWORD", "test-admin-pass")


sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from cryptography.fernet import Fernet

import database
from database import SessionLocal, ExecutorAccount, CoreSwitchConfig, CoreSwitchDay, UserModel
import executor_accounts as ea
import executor_control as ec
import core_switch_signal as css
import core_switch_engine as cse
import core_switch_market as csm

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "core_switch_brain_modes.csv")
DAY = datetime.date(2026, 12, 6)


def _clean_db_files():
    for path in ["kabroda_test_core_switch.db", "kabroda_test_core_switch.db-journal"]:
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("EXECUTOR_CREDENTIAL_KEY", Fernet.generate_key().decode("utf-8"))
    monkeypatch.setattr(cse, "_alert", lambda account, text: None)
    monkeypatch.setattr(cse, "_notify_switch", lambda account, row: None)
    _clean_db_files()
    database.init_db()
    s = SessionLocal()
    for m in (CoreSwitchDay, CoreSwitchConfig, ExecutorAccount, database.ExecutorGlobalConfig):
        s.query(m).delete()
    s.commit()
    yield s
    s.close()
    database.engine.dispose()
    _clean_db_files()


def _closes(last_close: float, sma_level: float, day: datetime.date = DAY, n: int = 60):
    """n completed closes ending day-1: 49 at sma_level-ish so the 50-day average is set, last = last_close."""
    out = []
    for i in range(n, 0, -1):
        d = day - datetime.timedelta(days=i)
        out.append((d, last_close if i == 1 else sma_level))
    return out


UP_CLOSES = _closes(110.0, 100.0)
FLAT_CLOSES = _closes(90.0, 100.0)


def _setup(db, mode="DRY_RUN", allocation=1000.0, dedicated=True, qty=None, entry=None, position_id=None):
    acct = ea.create_account(db, user_id=1, label=f"cs_{mode}")
    db.flush()
    acct.mode = mode
    acct.market_type = "CORE_SWITCH" if dedicated else "CRYPTO_PERP"
    if mode == "LIVE":
        ea.set_credentials(db, acct, api_key="k", api_secret="s", set_by="t@kabroda.com")
    cfg = CoreSwitchConfig(account_id=acct.id, enabled=True, allocation_usd=allocation, book_equity_usd=allocation,
                           high_water_usd=allocation, drawdown_pause_pct=0.40, paused=False,
                           position_qty=qty, position_entry_price=entry, position_id=position_id)
    db.add(cfg)
    db.commit()
    return acct, cfg


def _at(h, m=5):
    return datetime.datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=datetime.timezone.utc)


def _run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ signal

def test_signal_matches_brain_rule_on_real_btc_closes():
    """Fixture = Binance BTCUSDT daily closes 2023-09..2024-05 with the Brain's own
    mode per day (core_switch.py run(): (close > close.rolling(50).mean()).shift(1))."""
    rows = list(csv.DictReader(open(FIXTURE)))
    closes = [(datetime.date.fromisoformat(r["day"]), float(r["close"])) for r in rows]
    checked = 0
    for r in rows:
        d = datetime.date.fromisoformat(r["day"])
        got = css.evaluate(closes, d)["mode"]
        want = r["brain_mode"] or None
        assert got == want, (r["day"], got, want)
        checked += want is not None
    assert checked >= 200


def test_signal_up_flat_and_equal_is_flat():
    assert css.evaluate(UP_CLOSES, DAY)["mode"] == "UP"
    assert css.evaluate(FLAT_CLOSES, DAY)["mode"] == "FLAT"
    assert css.evaluate(_closes(100.0, 100.0), DAY)["mode"] == "FLAT"   # at the average = not above


def test_signal_fails_safe_on_missing_or_short_data():
    assert css.evaluate(UP_CLOSES[:-1], DAY)["mode"] is None                     # yesterday missing
    gap = [c for c in UP_CLOSES if c[0] != DAY - datetime.timedelta(days=20)]
    assert css.evaluate(gap, DAY)["mode"] is None                                # hole in the 50 days
    assert css.evaluate(UP_CLOSES[-49:], DAY)["mode"] is None                    # only 49 closes


def test_action_table():
    assert css.action_for("FLAT", "UP") == "ENTER_LONG"
    assert css.action_for("UP", "FLAT") == "EXIT_LONG"
    assert css.action_for("UP", "UP") == "HOLD"
    assert css.action_for("FLAT", "FLAT") == "HOLD"
    assert css.action_for("UP", None) == "NONE"


def test_market_strips_forming_candle():
    t0 = int(datetime.datetime(2026, 12, 4, tzinfo=datetime.timezone.utc).timestamp())
    candles = [{"time": t0, "close": 1.0}, {"time": t0 + 86400, "close": 2.0}]
    now = t0 + 86400 + 3600            # day 2 still forming
    assert csm.candles_to_closes(candles, now_ts=now) == [(datetime.date(2026, 12, 4), 1.0)]


# ------------------------------------------------------------------ DRY_RUN engine

def test_dry_run_enters_once_and_is_idempotent(db):
    acct, cfg = _setup(db)
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0)))
    db.commit()
    assert (row.status, row.action, row.mode) == ("DONE", "ENTER_LONG", "UP")
    assert cfg.position_qty == pytest.approx(1000.0 / 110.0)
    assert cfg.book_equity_usd == pytest.approx(1000.0 - 1000.0 * cse.TAKER_FEE)
    again = _run(cse.process_account(db, acct, cfg, DAY, FLAT_CLOSES, _at(0, 10)))
    assert again.id == row.id and again.action == "ENTER_LONG"          # terminal row untouched
    assert db.query(CoreSwitchDay).count() == 1


def test_dry_run_exit_books_pnl(db):
    acct, cfg = _setup(db, qty=10.0, entry=80.0)
    row = _run(cse.process_account(db, acct, cfg, DAY, FLAT_CLOSES, _at(0)))
    assert (row.status, row.action) == ("DONE", "EXIT_LONG")
    assert cfg.position_qty is None
    assert cfg.book_equity_usd == pytest.approx(1000.0 + 10.0 * (90.0 - 80.0) - 10.0 * 90.0 * cse.TAKER_FEE)


def test_hold_places_nothing(db):
    acct, cfg = _setup(db)
    row = _run(cse.process_account(db, acct, cfg, DAY, FLAT_CLOSES, _at(0)))
    assert (row.status, row.action) == ("DONE", "HOLD") and cfg.position_qty is None


def test_waits_for_data_then_skips(db):
    acct, cfg = _setup(db)
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES[:-1], _at(0, 10)))
    assert row.status == "WAITING_DATA"
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES[:-1], _at(0, 31)))
    assert row.status == "SKIPPED_NO_DATA" and cfg.position_qty is None


def test_missed_window(db):
    acct, cfg = _setup(db)
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(6, 1)))
    assert row.status == "MISSED_WINDOW" and cfg.position_qty is None


def test_kill_switch_blocks(db):
    acct, cfg = _setup(db)
    acct.kill_switch_engaged = True
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0)))
    assert row.status == "BLOCKED" and cfg.position_qty is None


def test_drawdown_pauses(db):
    acct, cfg = _setup(db, qty=10.0, entry=150.0)      # mark = 1000 + 10*(90-150) = 400 < 0.6*1000
    row = _run(cse.process_account(db, acct, cfg, DAY, FLAT_CLOSES, _at(0)))
    assert row.status == "PAUSED" and cfg.paused and cfg.position_qty == 10.0


def test_run_once_ignores_undedicated_accounts(db):
    acct, cfg = _setup(db, dedicated=False)
    n = _run(cse.run_once(now_utc=_at(0), closes=UP_CLOSES))
    assert n == 0 and db.query(CoreSwitchDay).count() == 0


def test_run_once_does_nothing_before_0002(db):
    _setup(db)
    assert _run(cse.run_once(now_utc=_at(0, 1), closes=UP_CLOSES)) == 0


# ------------------------------------------------------------------ LIVE engine (fake exchange)

class FakeExec:
    def __init__(self, position=None, lev_ok=True, available=10_000.0, open_results=None, price=None):
        self.position, self.lev_ok, self.available, self.price = position, lev_ok, available, price
        self.open_results = list(open_results or [])
        self.opened, self.closed = [], []

    def client_for(self, account):
        return object()

    async def read_long_position(self, client):
        return self.position, None

    async def verify_one_x_isolated(self, client):
        return (True, "ok") if self.lev_ok else (False, "BTCUSDT is 10x")

    async def available_usdt(self, client):
        return self.available

    async def current_price(self):
        return self.price

    async def open_long(self, client, notional, price):
        self.opened.append((notional, price))
        res = self.open_results.pop(0) if self.open_results else {
            "ok": True, "qty": round(notional / price, 3), "fill_price": price + 1, "order_id": "o1",
            "position_id": "p1", "fee": 0.5}
        if res.get("ok"):
            self.position = {"qty": res["qty"], "avgOpenPrice": res["fill_price"], "positionId": "p1"}
        return res

    async def close_long(self, client, position_id):
        self.closed.append(position_id)
        self.position = None
        return {"ok": True, "exit_price": 91.0, "fee": 0.3, "realized_pnl": 5.0}


def _live_on(db):
    ec.enable_live_orders(db, reason="test", by="t")
    db.commit()


def test_live_blocked_when_live_orders_off(db):
    acct, cfg = _setup(db, mode="LIVE")
    fx = FakeExec()
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "BLOCKED" and fx.opened == []


def test_live_entry(db):
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    fx = FakeExec()
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "DONE" and row.fill_price == 111.0 and cfg.position_id == "p1"
    assert fx.opened == [(1000.0, 110.0)]


def test_live_refuses_without_1x(db):
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    fx = FakeExec(lev_ok=False)
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "REFUSED" and fx.opened == []


def test_live_refuses_without_enough_usdt(db):
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    fx = FakeExec(available=500.0)
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "REFUSED" and fx.opened == []


def test_live_entry_sized_inside_real_balance_after_funding(db):
    """Funding paid on an earlier long left the real balance below the book:
    size to 98% of what is there, priced at the current price."""
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    fx = FakeExec(available=950.0, price=112.0)
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "DONE" and fx.opened == [(pytest.approx(931.0), 112.0)]


def test_live_mismatch_places_nothing(db):
    acct, cfg = _setup(db, mode="LIVE")                       # book flat
    _live_on(db)
    fx = FakeExec(position={"qty": 1, "avgOpenPrice": 100, "positionId": "x"})   # exchange long
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "MISMATCH" and fx.opened == [] and fx.closed == []


def test_live_hold_checks_exchange_daily(db):
    acct, cfg = _setup(db, mode="LIVE", qty=9.0, entry=100.0, position_id="p9")
    fx = FakeExec(position=None)                              # book long, exchange flat
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "MISMATCH"


def test_live_exit(db):
    acct, cfg = _setup(db, mode="LIVE", qty=9.0, entry=100.0, position_id="p9")
    _live_on(db)
    fx = FakeExec(position={"qty": 9.0, "avgOpenPrice": 100.0, "positionId": "p9"})
    row = _run(cse.process_account(db, acct, cfg, DAY, FLAT_CLOSES, _at(0), executor=fx))
    assert row.status == "DONE" and fx.closed == ["p9"] and cfg.position_qty is None
    assert cfg.book_equity_usd == pytest.approx(1000.0 + 9.0 * (91.0 - 100.0) - 9.0 * 91.0 * cse.TAKER_FEE)


def test_live_retries_then_errors(db):
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    fx = FakeExec(open_results=[{"ok": False, "error": "busy"}] * 3)
    for minute in (5, 6, 7):
        row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0, minute), executor=fx))
        db.commit()
    assert row.status == "ERROR" and row.attempts == 3 and len(fx.opened) == 3 and cfg.position_qty is None


def test_live_resumes_after_crash_without_second_order(db):
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    row = CoreSwitchDay(account_id=acct.id, day_key=DAY.isoformat(), status="PENDING", attempts=1,
                        exchange_order_id="o1", action="ENTER_LONG")
    db.add(row)
    db.commit()
    fx = FakeExec(position={"qty": 9.0, "avgOpenPrice": 111.0, "positionId": "p1"})
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0, 8), executor=fx))
    assert row.status == "DONE" and fx.opened == [] and cfg.position_qty == 9.0


def test_live_hold_when_exchange_matches_places_nothing(db):
    acct, cfg = _setup(db, mode="LIVE", qty=9.0, entry=100.0, position_id="p9")
    fx = FakeExec(position={"qty": 9.0, "avgOpenPrice": 100.0, "positionId": "p9"})
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert (row.status, row.action) == ("DONE", "HOLD") and fx.opened == [] and fx.closed == []


# ------------------------------------------------------------------ executor against a fake Bitunix client

class FakeClient:
    def __init__(self, positions=None, leverage=1, margin_mode="ISOLATION"):
        self.positions = positions or []
        self.leverage, self.margin_mode = leverage, margin_mode
        self.orders = []

    async def get_trading_pairs(self, symbol):
        return {"code": 0, "data": [{"symbol": "BTCUSDT", "basePrecision": 4, "minTradeVolume": "0.0001"}]}

    async def place_order(self, **kw):
        self.orders.append(kw)
        self.positions = [{"symbol": "BTCUSDT", "side": "BUY", "qty": kw["qty"], "avgOpenPrice": "100000", "positionId": "p1"}]
        return {"code": 0, "data": {"orderId": "o1"}}

    async def get_order_detail(self, order_id):
        return {"code": 0, "data": {"status": "FILLED"}}

    async def get_position(self, symbol):
        return {"code": 0, "data": self.positions}

    async def get_history_trades(self, **kw):
        return {"code": 0, "data": {"tradeList": []}}

    async def get_leverage_and_margin_mode(self, symbol):
        return {"code": 0, "data": {"leverage": self.leverage, "marginMode": self.margin_mode}}


def test_open_long_floors_qty_to_lot_step():
    import core_switch_executor as cx
    c = FakeClient()
    res = _run(cx.open_long(c, 1000.0, 98765.0))        # 0.010125... BTC
    assert res["ok"] and c.orders[0]["qty"] == "0.0101"   # floored to 4 decimals, never rounded up
    assert (c.orders[0]["side"], c.orders[0]["trade_side"], c.orders[0]["order_type"]) == ("BUY", "OPEN", "MARKET")


def test_open_long_refuses_below_minimum():
    import core_switch_executor as cx
    c = FakeClient()
    res = _run(cx.open_long(c, 5.0, 98765.0))            # 0.00005 BTC -> floors to 0.0000
    assert not res["ok"] and c.orders == []


def test_leverage_check_reads_exchange():
    import core_switch_executor as cx
    assert _run(cx.verify_one_x_isolated(FakeClient()))[0] is True
    assert _run(cx.verify_one_x_isolated(FakeClient(leverage=10)))[0] is False
    assert _run(cx.verify_one_x_isolated(FakeClient(margin_mode="CROSS")))[0] is False


def test_two_longs_is_ambiguous():
    import core_switch_executor as cx
    p = {"symbol": "BTCUSDT", "side": "BUY", "qty": "1", "avgOpenPrice": "1", "positionId": "a"}
    pos, err = _run(cx.read_long_position(FakeClient(positions=[p, dict(p, positionId="b")])))
    assert pos is None and "ambiguous" in err


# ------------------------------------------------------------------ LIVE gate (replaces the Traveler sizing gate, 2026-12-05 strip)

def test_going_live_needs_credentials_allocation_and_phrase(db):
    acct = ea.create_account(db, user_id=1, label="cs_gate")
    db.commit()
    with pytest.raises(ValueError, match="credentials"):
        ea.set_account_mode(db, acct, "LIVE", by="t", confirm=ea.LIVE_TRADING_CONFIRM_PHRASE)
    ea.set_credentials(db, acct, api_key="k", api_secret="s", set_by="t")
    with pytest.raises(ValueError, match="allocation"):
        ea.set_account_mode(db, acct, "LIVE", by="t", confirm=ea.LIVE_TRADING_CONFIRM_PHRASE)
    db.add(CoreSwitchConfig(account_id=acct.id, enabled=False, allocation_usd=500.0, drawdown_pause_pct=0.4, paused=False))
    db.commit()
    with pytest.raises(ValueError, match="confirm phrase"):
        ea.set_account_mode(db, acct, "LIVE", by="t", confirm="nope")
    ea.set_account_mode(db, acct, "LIVE", by="t", confirm=ea.LIVE_TRADING_CONFIRM_PHRASE)
    assert acct.mode == "LIVE"
    ea.set_account_mode(db, acct, "DRY_RUN", by="t")          # back down needs nothing
    assert acct.mode == "DRY_RUN"


# ------------------------------------------------------------------ config route

def test_config_route_requires_dedicate_confirm(db):
    from fastapi.testclient import TestClient
    import auth
    from main import app
    db.query(UserModel).filter(UserModel.email == "cs_owner@kabroda.com").delete()
    owner = UserModel(email="cs_owner@kabroda.com", password_hash=auth.hash_password("ownerpass123"),
                      username="csowner", tier="basic", is_admin=False, subscription_status="active")
    db.add(owner)
    db.commit()
    acct = ea.create_account(db, user_id=owner.id, label="cs_route")
    db.commit()
    client = TestClient(app)
    client.post("/login", data={"email": "cs_owner@kabroda.com", "password": "ownerpass123"})
    url = f"/api/executor/accounts/{acct.id}/core-switch-config"
    r = client.post(url, json={"enabled": True})
    assert r.status_code == 400 and "allocation" in r.json()["error"]
    r = client.post(url, json={"allocation_usd": 500, "enabled": True})
    assert r.status_code == 400 and "DEDICATE" in r.json()["error"]
    r = client.post(url, json={"allocation_usd": 500, "enabled": True, "confirm": "DEDICATE"})
    assert r.status_code == 200 and r.json()["config"]["dedicated"] and r.json()["config"]["enabled"]
    r = client.get(url)
    assert r.status_code == 200 and r.json()["config"]["allocation_usd"] == 500
    db.query(UserModel).filter(UserModel.email == "cs_owner@kabroda.com").delete()
    db.commit()


# ------------------------------------------------------------------ 2026-12-05 fixes: practice mode vs the global kill switch; add funds

def test_global_kill_switch_does_not_stop_practice_mode(db):
    acct, cfg = _setup(db)
    ec.engage_global_kill_switch(db, reason="test", by="t")
    db.commit()
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0)))
    assert (row.status, row.action) == ("DONE", "ENTER_LONG")
    assert cfg.position_qty == pytest.approx(1000.0 / 110.0)


def test_global_kill_switch_still_blocks_live(db):
    acct, cfg = _setup(db, mode="LIVE")
    _live_on(db)
    ec.engage_global_kill_switch(db, reason="test", by="t")
    db.commit()
    fx = FakeExec()
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0), executor=fx))
    assert row.status == "BLOCKED" and "global" in row.note and fx.opened == []


def test_account_kill_switch_still_stops_practice_mode(db):
    acct, cfg = _setup(db)
    acct.kill_switch_engaged = True
    db.commit()
    row = _run(cse.process_account(db, acct, cfg, DAY, UP_CLOSES, _at(0)))
    assert row.status == "BLOCKED" and cfg.position_qty is None


def _owner_client(db, email):
    from fastapi.testclient import TestClient
    import auth
    from main import app
    db.query(UserModel).filter(UserModel.email == email).delete()
    owner = UserModel(email=email, password_hash=auth.hash_password("ownerpass123"), username=email.split("@")[0],
                      tier="basic", is_admin=False, subscription_status="active")
    db.add(owner)
    db.commit()
    client = TestClient(app)
    client.post("/login", data={"email": email, "password": "ownerpass123"})
    return client, owner


def test_add_funds_raises_money_in_book_and_high_water(db):
    client, owner = _owner_client(db, "cs_funds@kabroda.com")
    acct = ea.create_account(db, user_id=owner.id, label="cs_funds")
    db.commit()
    url = f"/api/executor/accounts/{acct.id}/core-switch-config"
    r = client.post(url, json={"add_funds_usd": 100})
    assert r.status_code == 400 and "allocation" in r.json()["error"]
    client.post(url, json={"allocation_usd": 500, "enabled": True, "confirm": "DEDICATE"})
    for bad in ({"add_funds_usd": 0}, {"add_funds_usd": -5}, {"add_funds_usd": 100, "allocation_usd": 900}):
        assert client.post(url, json=bad).status_code == 400, bad
    r = client.post(url, json={"add_funds_usd": 100})
    c = r.json()["config"]
    assert r.status_code == 200 and (c["allocation_usd"], c["book_equity_usd"], c["high_water_usd"]) == (600, 600, 600)
    db.query(UserModel).filter(UserModel.id == owner.id).delete()
    db.commit()


def test_add_funds_works_while_holding_a_long_and_is_used_at_the_next_entry(db):
    client, owner = _owner_client(db, "cs_funds2@kabroda.com")
    acct, cfg = _setup(db, qty=5.0, entry=100.0)          # holding a long, book 1000
    acct.user_id = owner.id
    db.commit()
    r = client.post(f"/api/executor/accounts/{acct.id}/core-switch-config", json={"add_funds_usd": 100})
    assert r.status_code == 200
    db.refresh(cfg)
    assert (cfg.allocation_usd, cfg.book_equity_usd, cfg.high_water_usd, cfg.position_qty) == (1100, 1100, 1100, 5.0)
    # the long is unchanged now; the exit books its P&L on top of the bigger book ...
    _run(cse.process_account(db, acct, cfg, DAY, FLAT_CLOSES, _at(0)))
    assert cfg.book_equity_usd == pytest.approx(1100 + 5.0 * (90.0 - 100.0) - 5.0 * 90.0 * cse.TAKER_FEE)
    # ... and the next entry is sized from it
    book = cfg.book_equity_usd
    day2 = DAY + datetime.timedelta(days=1)
    _run(cse.process_account(db, acct, cfg, day2, _closes(110.0, 100.0, day=day2), _at(0).replace(day=day2.day)))
    assert cfg.position_qty == pytest.approx(book / 110.0)
    db.query(UserModel).filter(UserModel.id == owner.id).delete()
    db.commit()
