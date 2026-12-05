# core_switch_executor.py
# ==============================================================================
# CORE SWITCH -- real Bitunix calls (LIVE accounts only). Futures-only
# edition: UP = 1x long BTCUSDT perp, FLAT = no position.
# Spec: Kabroda AI Brain repo ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md section 3.
#
# Reuses only proven, already-verified client calls (executor_bitunix_client.py:
# place_order MARKET BUY/OPEN, get_order_detail, get_position, close_position
# = flash close, get_trading_pairs, get_leverage_and_margin_mode, get_balance,
# get_history_trades). Never changes leverage (that client deliberately has no
# change_leverage(); Andy's standing rule) -- it READS it and refuses to enter
# unless BTCUSDT is 1x and ISOLATION on the account. Position side on the wire
# is "BUY" (executor_bitunix_client.get_position()'s own correction note).
# Every function returns a result dict and never raises for an exchange-level
# error; the engine decides what to record and whether to retry.
# ==============================================================================

from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional, Tuple

import executor_accounts
import executor_sizing
import market_data

SYMBOL = "BTCUSDT"
_CONFIRM_INTERVAL_SEC = 1.0
_CONFIRM_ATTEMPTS = 10


def client_for(account):
    import executor_bitunix_client
    api_key, api_secret = executor_accounts.get_decrypted_credentials(account)
    if not api_key or not api_secret:
        raise ValueError(f"account {account.id} has no credentials set -- cannot place real orders")
    return executor_bitunix_client.BitunixClient(api_key, api_secret)


def _ok(resp: Dict[str, Any]) -> bool:
    return resp.get("code") in (0, None)


async def read_long_position(client) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(position or None, error or None). More than one open BTCUSDT long is
    ambiguous -> error (never guess)."""
    resp = await client.get_position(SYMBOL)
    if not _ok(resp):
        return None, f"get_position error code={resp.get('code')} msg={resp.get('msg')!r}"
    longs = [p for p in (resp.get("data") or []) if p.get("symbol") == SYMBOL and p.get("side") == "BUY"]
    if len(longs) > 1:
        return None, f"found {len(longs)} open BTCUSDT longs -- ambiguous, refusing to act"
    return (longs[0] if longs else None), None


async def verify_one_x_isolated(client) -> Tuple[bool, str]:
    resp = await client.get_leverage_and_margin_mode(SYMBOL)
    if not _ok(resp):
        return False, f"leverage check failed code={resp.get('code')} msg={resp.get('msg')!r}"
    data = resp.get("data") or {}
    try:
        lev = int(data.get("leverage"))
    except (TypeError, ValueError):
        return False, f"leverage not readable from {data!r}"
    mm = str(data.get("marginMode") or "").upper()
    if lev != 1 or mm != "ISOLATION":
        return False, (f"BTCUSDT on this account is {lev}x {mm or '?'}; Core Switch needs 1x ISOLATION "
                       f"(set it on Bitunix by hand; the bot never changes leverage)")
    return True, "1x ISOLATION verified on the exchange"


async def available_usdt(client) -> Optional[float]:
    resp = await client.get_balance()
    if not _ok(resp):
        return None
    try:
        return float((resp.get("data") or {}).get("available", 0) or 0)
    except (TypeError, ValueError, AttributeError):
        return None


async def current_price() -> Optional[float]:
    """Last Bitunix 5m close (public data) -- sizes the entry at today's price,
    not yesterday's close, so qty x fill price stays inside the margin."""
    try:
        candles = await market_data.fetch_bitunix_5m(SYMBOL, target_bars=2)
        return float(candles[-1]["close"]) if candles else None
    except Exception:
        return None


async def _pair(client) -> Dict[str, Any]:
    resp = await client.get_trading_pairs(SYMBOL)
    if not _ok(resp):
        raise ValueError(f"get_trading_pairs error code={resp.get('code')} msg={resp.get('msg')!r}")
    for p in resp.get("data") or []:
        if p.get("symbol") == SYMBOL:
            return {"base_precision": int(p["basePrecision"]), "min_trade_volume": float(p["minTradeVolume"])}
    raise ValueError("BTCUSDT missing from get_trading_pairs")


async def _fee_for_order(client, order_id: str) -> Optional[float]:
    import executor_bitunix_client
    try:
        resp = await client.get_history_trades(order_id=order_id)
        trades = (resp.get("data") or {}).get("tradeList") or []
        return executor_bitunix_client.sum_trade_fees_and_pnl(trades)["fee"]
    except Exception:
        return None


async def open_long(client, notional_usd: float, ref_price: float) -> Dict[str, Any]:
    """Market buy of notional_usd / ref_price BTC (floored to the lot step).
    Returns {ok, qty, fill_price, order_id, position_id, fee, error}."""
    try:
        pair = await _pair(client)
        qty_str = executor_sizing.round_qty_to_precision(notional_usd / ref_price, pair["base_precision"])
        if float(qty_str) < pair["min_trade_volume"]:
            return {"ok": False, "error": f"qty {qty_str} below Bitunix minimum {pair['min_trade_volume']}"}
        resp = await client.place_order(symbol=SYMBOL, qty=qty_str, side="BUY", trade_side="OPEN", order_type="MARKET")
        order_id = (resp.get("data") or {}).get("orderId")
        if not _ok(resp) or not order_id:
            return {"ok": False, "error": f"place_order failed code={resp.get('code')} msg={resp.get('msg')!r}"}
        status = None
        for _ in range(_CONFIRM_ATTEMPTS):
            d = await client.get_order_detail(order_id=order_id)
            status = (d.get("data") or {}).get("status") if _ok(d) else None
            if status == "FILLED":
                break
            await asyncio.sleep(_CONFIRM_INTERVAL_SEC)
        if status != "FILLED":
            return {"ok": False, "order_id": order_id, "error": f"order {order_id} not FILLED after confirm window (last status {status})"}
        pos, err = await read_long_position(client)
        if err or pos is None:
            return {"ok": False, "order_id": order_id, "error": err or "order FILLED but no open long found"}
        return {"ok": True, "qty": float(pos.get("qty") or qty_str), "fill_price": float(pos["avgOpenPrice"]),
                "order_id": order_id, "position_id": str(pos["positionId"]), "fee": await _fee_for_order(client, order_id)}
    except Exception as e:
        return {"ok": False, "error": f"exception: {e}"}


async def close_long(client, position_id: str) -> Dict[str, Any]:
    """Flash-closes the whole long, confirms it's gone, approximates the exit
    at the last Bitunix 5m close (close_position carries no fill price --
    same accepted convention as alt_matrix_executor.market_close()).
    Returns {ok, exit_price, fee, realized_pnl, error}."""
    import executor_bitunix_client
    try:
        resp = await client.close_position(position_id)
        if not _ok(resp):
            return {"ok": False, "error": f"close_position failed code={resp.get('code')} msg={resp.get('msg')!r}"}
        still = None
        for _ in range(_CONFIRM_ATTEMPTS):
            await asyncio.sleep(_CONFIRM_INTERVAL_SEC)
            still, err = await read_long_position(client)
            if err is None and still is None:
                break
        if still is not None:
            return {"ok": False, "error": "close reported but the long is still open after the confirm window"}
        candles = await market_data.fetch_bitunix_5m(SYMBOL, target_bars=2)
        exit_price = float(candles[-1]["close"]) if candles else None
        fee = pnl = None
        try:
            h = await client.get_history_trades(position_id=position_id)
            s = executor_bitunix_client.sum_trade_fees_and_pnl((h.get("data") or {}).get("tradeList") or [])
            fee, pnl = s["fee"], s["realized_pnl"]
        except Exception:
            pass
        return {"ok": True, "exit_price": exit_price, "fee": fee, "realized_pnl": pnl}
    except Exception as e:
        return {"ok": False, "error": f"exception: {e}"}
