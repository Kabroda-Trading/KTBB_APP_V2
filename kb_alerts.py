"""KB Alerts (2026-12-05, Andy): every TradingView alert in one clean list on kabroda.com, one short phone message each,
and a tap-for-details card that explains what the alert is.

Flow: TradingView alert (Webhook URL = https://<site>/api/kb/alerts/in/<KB_ALERTS_TOKEN>) -> POST, body = the alert
message -> saved as a KbAlert row first -> one Telegram message in the background -> /alerts page.

Two kinds of body:
  * "kb": JSON from a KB indicator (KB Setup Board), e.g.
      {"kb":1,"setup":"NM1","side":"short","symbol":"BTCUSDT.P","tf":"15","price":54038.5,"stop":54880.0,"target":51514.0}
  * "text": anything else (any existing TradingView alert); shown as sent. If the text names a known setup, its card
    is attached.

TradingView sends the message as the body (JSON content type if the message is valid JSON, else text/plain), only to
ports 80/443, and cancels a request that takes over 3 seconds (TradingView help, "How to configure webhook alerts",
support 43000529348, read 2026-12-05). So the route saves and answers at once; the phone message goes after.
TradingView can't add headers, so the secret sits in the URL path; it fails closed when KB_ALERTS_TOKEN is unset.

Setup cards: the records are copied from the Kabroda AI Brain repo, ANDY/BTC_SETUP_BOARD_2026-12-05.md and
btc_research/bias_retest/S4B3_PLAN.md. None of these setups has passed the full test after costs; the cards say so.
2026-12-06: corrected per the outside audit (Brain repo ANDY/AUDIT_TRADINGVIEW_2026-12-05.md): RS "stop/target" are
untested measuring lines (KOS_PLAN.md v2: net -0.066%, t -2.27); NM2 lost after costs on both build halves
(brt_build.csv row 15m BB market tight M3 4h200 NY: -0.34R t -2.62 / -0.32R t -2.99); alert 3R vs chart 3R; one
trade at a time in the test.
"""
from __future__ import annotations

import hmac
import json
import os
import re
from typing import Any, Dict, Optional

ENV_TOKEN = "KB_ALERTS_TOKEN"
MAX_BODY = 16384

CARDS: Dict[str, Dict[str, Any]] = {
    "RS": {
        "code": "RS",
        "name": "Range spike",
        "chart": "15m",
        "what": "A 15-minute candle more than twice the size of the average candle of the last 50. The market just "
                "got a hard push. Long when the big candle closes up and EMA 21 is above EMA 55; short when it closes "
                "down and EMA 21 is below EMA 55. Any time of day.",
        "levels": "The two dashed lines are 2 ATR from the close, one each way. The test asked which one price hits "
                  "first. The alert message calls them \"stop\" and \"target\", but that 1:1 trade was never tested: "
                  "they are measuring lines, not a trade plan. The RS trades that were tested lost after fees "
                  "(unseen years: -0.066% a trade, t -2.27).",
        "record": "Price hit the line in the spike's direction first 53.6% of the time vs 49.9% for random entries "
                  "(1,193 setups, unseen years 2020-22). A small real lean, but no trade built on it made money after "
                  "fees. Use it as context, not as a trade.",
        "status": "Setup moves (tested); trade not passed, lost after fees",
    },
    "NM1": {
        "code": "NM1",
        "name": "1h VWAP cross, New York morning",
        "chart": "1h signal, marked on 15m",
        "what": "The hourly candle closed on the other side of the day's VWAP (the yellow line: the average price paid "
                "today, weighted by volume; it restarts at midnight UTC). Long when it crosses up, short when it "
                "crosses down. Only for hours closing 8:00-12:00 New York, Monday-Friday.",
        "levels": "Entry at the next candle's open. Stop half an ATR past the VWAP. Take half off at 3R, then trail the "
                  "rest 2 ATR behind the best price. The alert's 3R price is worked out from the signal close; the "
                  "chart redraws it from the next open, so the two differ slightly. The test took one trade at a time: "
                  "an alert while an earlier NM1 trade is still open has no record.",
        "record": "Unseen years 2020-22: +0.24R a trade before fees (t 1.81; the pass mark is 2.33). After costs: "
                  "+0.09R unseen, about 0 on 2022-25 (-0.003R). Forward test from 2026-12-06, judged at 40 trades.",
        "status": "Candidate, not passed",
    },
    "NM2": {
        "code": "NM2",
        "name": "Bollinger breakout with the 4h trend, New York morning",
        "chart": "15m",
        "what": "A 15-minute candle closed outside the Bollinger Band (20, 2) in the direction of the bigger trend: "
                "long above the upper band when the last 4h candle closed above its 200 average, short below the "
                "lower band when it closed below. Only for candles closing 8:00-12:00 New York, Monday-Friday.",
        "levels": "Entry at the next candle's open. Stop half an ATR past the band. Take half off at 3R, then trail the "
                  "rest 2 ATR behind the best price. The alert's 3R price is worked out from the signal close; the "
                  "chart redraws it from the next open, so the two differ slightly. The test took one trade at a time: "
                  "an alert while an earlier NM2 trade is still open has no record.",
        "record": "Unseen years 2020-22: +0.31R a trade before fees (t 2.31), just short of the pass mark of 2.33. "
                  "After costs it lost money: -0.34R and -0.32R a trade on the two halves of 2022-25 (t -2.62 and "
                  "-2.99, about 350 trades each, a loss too steady to be luck), -0.04R on the unseen years. Its stops "
                  "are tight, so fees eat about half an R a trade. Forward test from 2026-12-06, judged at 40 trades.",
        "status": "Not passed: lost money after costs",
    },
}

_TEXT_CODES = [("NM1", re.compile(r"\bNM1\b", re.I)), ("NM2", re.compile(r"\bNM2\b", re.I)),
               ("RS", re.compile(r"\bRS\b|range spike", re.I))]

# Cards for other alert types (2026-12-05, Andy: the Claude in his other project supplies the details for its own
# alerts). Optional file next to this one: a JSON list of {code, match, name, what, levels, record, status}; `match` is a
# regular expression on the alert text (case-insensitive). Checked before the built-in codes above; a bad entry is
# skipped with a log line, never fatal.
EXTRA_CARDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb_alert_cards.json")
_FIELDS = ("code", "match", "name", "what", "levels", "record", "status")


def load_extra_cards(path: str = EXTRA_CARDS_FILE):
    out = []
    if not os.path.exists(path):
        return out
    try:
        with open(path, encoding="utf-8") as f:
            items = json.load(f)
    except Exception as e:
        print(f"[KB ALERTS] {path} unreadable: {e}")
        return out
    for it in items if isinstance(items, list) else []:
        try:
            if not all(isinstance(it.get(k), str) and it.get(k).strip() for k in _FIELDS):
                print(f"[KB ALERTS] card skipped (missing fields): {it!r:.80}")
                continue
            code = it["code"].strip().upper()
            if code in CARDS:
                continue
            card = {k: it[k].strip() for k in _FIELDS if k != "match"}
            card["code"] = code
            out.append((code, re.compile(it["match"], re.I), card))
        except (re.error, AttributeError, TypeError) as e:
            print(f"[KB ALERTS] card skipped: {e}")
    return out


_EXTRA = load_extra_cards()


def all_cards() -> Dict[str, Dict[str, Any]]:
    return {**CARDS, **{code: card for code, _, card in _EXTRA}}


def token_ok(given: str) -> Optional[bool]:
    """None = not configured (fail closed); else whether the token matches."""
    expected = os.getenv(ENV_TOKEN, "")
    if not expected:
        return None
    return hmac.compare_digest(given or "", expected)


def _num(v) -> Optional[float]:
    try:
        f = float(v)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _first_line(text: str, n: int = 140) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:n]
    return ""


def parse(raw: str) -> Dict[str, Any]:
    """Turn a webhook body into KbAlert fields. Never raises."""
    raw = raw or ""
    data = None
    s = raw.strip()
    if s.startswith("{"):
        try:
            data = json.loads(s)
        except ValueError:
            data = None
    if isinstance(data, dict) and data.get("kb"):
        setup = str(data.get("setup") or "").upper() or None
        side = str(data.get("side") or "").lower() or None
        if side not in ("long", "short"):
            side = None
        out = dict(kind="kb", setup=setup, side=side,
                   symbol=(str(data.get("symbol")) if data.get("symbol") else None),
                   timeframe=(str(data.get("tf")) if data.get("tf") else None),
                   price=_num(data.get("price")), stop=_num(data.get("stop")), target=_num(data.get("target")))
        name = CARDS[setup]["name"] if setup in CARDS else (setup or "KB alert")
        out["title"] = f"{setup or 'KB'} {side.upper() if side else ''} · {name}".replace("  ", " ")[:140]
        return out
    setup = None
    for code, rx in [(c, r) for c, r, _ in _EXTRA] + _TEXT_CODES:
        if rx.search(raw):
            setup = code
            break
    return dict(kind="text", setup=setup, side=None, symbol=None, timeframe=None, price=None, stop=None, target=None,
                title=_first_line(raw) or "(empty alert)")


def fmt_price(x: Optional[float]) -> str:
    if x is None:
        return "-"
    return f"{x:,.1f}" if abs(x) >= 100 else f"{x:,.4g}"


def _tf_label(tf: Optional[str]) -> str:
    if not tf:
        return ""
    if tf.isdigit():
        m = int(tf)
        return f"{m // 60}h" if m >= 60 and m % 60 == 0 else f"{m}m"
    return tf


def telegram_text(a: Dict[str, Any], link: str) -> str:
    """One short phone message for an alert row (dict of KbAlert fields + raw)."""
    if a.get("kind") == "kb":
        card = CARDS.get(a.get("setup") or "")
        head = f"KB {a.get('setup') or ''} {(a.get('side') or '').upper()} · {a.get('symbol') or ''} {_tf_label(a.get('timeframe'))}"
        if a.get("setup") == "RS":
            lv = f"Close {fmt_price(a.get('price'))} · 2 ATR lines {fmt_price(a.get('target'))} / {fmt_price(a.get('stop'))}"
        else:
            lv = (f"Close {fmt_price(a.get('price'))} · Stop {fmt_price(a.get('stop'))} · 3R {fmt_price(a.get('target'))}"
                  " (entry = next open)")
        lines = [" ".join(head.split()), lv]
        if card:
            lines.append(card["name"] + ". " + card["status"] + ". You decide.")
        lines.append(link)
        return "\n".join(lines)
    body = (a.get("raw") or "").strip()
    if len(body) > 600:
        body = body[:600] + "…"
    card = all_cards().get(a.get("setup") or "")
    head = f"Alert · {card['name']}" if card else "Alert"
    return f"{head}\n{body}\n{link}"


def row_dict(r) -> Dict[str, Any]:
    return dict(id=r.id, received_at=(r.received_at.isoformat() + "Z") if r.received_at else None, kind=r.kind,
                setup=r.setup, side=r.side, symbol=r.symbol, timeframe=r.timeframe, tf_label=_tf_label(r.timeframe),
                price=r.price, stop=r.stop, target=r.target, title=r.title, raw=r.raw, telegram_sent=r.telegram_sent)


def telegram_chat_id() -> str:
    return os.getenv("KB_ALERTS_TELEGRAM_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID") or ""


def telegram_enabled() -> bool:
    return os.getenv("KB_ALERTS_TELEGRAM", "1").strip().lower() not in ("0", "false", "no", "off")


def send_telegram_for(alert_id: int, link: str) -> None:
    """Background task: send the phone message, then record whether it went. Never raises."""
    try:
        import notify
        from database import SessionLocal, KbAlert
        db = SessionLocal()
        try:
            r = db.query(KbAlert).filter_by(id=alert_id).first()
            if r is None:
                return
            ok = False
            if telegram_enabled() and telegram_chat_id():
                ok = notify._send_telegram_raw(telegram_chat_id(), telegram_text(row_dict(r), link))
            r.telegram_sent = bool(ok)
            db.commit()
        finally:
            db.close()
    except Exception as e:  # never break the webhook over a phone message
        print(f"[KB ALERTS] telegram step failed for alert {alert_id}: {e}")
