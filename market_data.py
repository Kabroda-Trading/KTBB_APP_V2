# market_data.py
# ==============================================================================
# KABRODA MARKET DATA -- public Bitunix candles for the kept site parts
# 2026-12-05 site strip: only what Core Switch (daily + 5m price) and the
# MetaSignals triage/watcher (4h, daily, BBWP intervals) read is left. The old
# Kraken/ccxt feed, the candle_history cache (written, never read) and the
# indicator helpers went with the removed systems; history is at git tag
# archive/pre-strip-2026-12-05. Depends only on aiohttp and the stdlib.
# ==============================================================================

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import aiohttp
def _normalize_symbol(symbol: str) -> str:
    s = (symbol or "").upper().strip()
    if s in ("BTC", "BTCUSDT"):
        return "BTC/USDT"
    if s in ("ETH", "ETHUSDT"):
        return "ETH/USDT"
    if s.endswith("USDT") and "/" not in s:
        return s.replace("USDT", "/USDT")
    return s


def confirmed_closes(candles: List[Dict[str, Any]], interval_seconds: int, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
    """Strips a trailing STILL-FORMING candle of any interval (5m = 300,
    4h = 14400, 1d = 86400). Bitunix returns the in-progress bar as the last
    row; its "close" is the live price, not a confirmed close. A candle is
    confirmed once now_ts >= candle["time"] (open time, seconds) +
    interval_seconds. Drops at most the one trailing candle.
    """
    if not candles:
        return candles
    if now_ts is None:
        now_ts = time.time()
    candle_open = candles[-1].get("time")
    if candle_open is not None and now_ts < candle_open + interval_seconds:
        return candles[:-1]
    return candles


# ---------------------------------------------------------------------------
# BITUNIX PUBLIC KLINE FEED (credential-free). The venue Core Switch trades on
# and the feed the MetaSignals triage reads.
# ---------------------------------------------------------------------------
_BITUNIX_BASE_URL = "https://fapi.bitunix.com"
_BITUNIX_KLINE_PATH = "/api/v1/futures/market/kline"
BITUNIX_BBWP_MIN_BARS = 865  # BBWP_PERIOD(96)+BBWP_LOOKBACK(768)=864 CONFIRMED


async def _bitunix_kline_page(
    session: aiohttp.ClientSession, symbol: str, interval: str, limit: int,
    end_time_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """One page of Bitunix's public kline endpoint. Returns the raw `data`
    rows (still string-typed, still descending) on success, or [] on ANY
    failure -- network exception, a non-zero `code`, or a malformed body.
    Verified live (2026-09-22): a malformed request returns HTTP 200 with
    `{"code": 2, "data": None, "msg": "must not be null"}` -- a bare
    `except Exception` around a naive `for row in resp["data"]` would let
    the resulting TypeError degrade this to zero bars silently forever,
    recreating the exact "silently dead" failure this feed exists to fix,
    just on a different exchange. Checking `code` explicitly and logging
    loudly is the whole point."""
    params: Dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": limit}
    if end_time_ms is not None:
        params["endTime"] = end_time_ms
    try:
        async with session.get(_BITUNIX_BASE_URL + _BITUNIX_KLINE_PATH, params=params,
                                timeout=aiohttp.ClientTimeout(total=10)) as resp:
            body = await resp.json()
    except Exception as e:
        print(f"[BITUNIX_4H] page request failed (network): {e}")
        return []
    if body.get("code") not in (0, None) or body.get("data") is None:
        print(f"[BITUNIX_4H] page request failed (code={body.get('code')} msg={body.get('msg')!r})")
        return []
    return body["data"]


async def _fetch_bitunix_candles(symbol: str, interval: str, target_bars: int, log_tag: str) -> List[Dict[str, Any]]:
    """Generic Bitunix kline fetch -- paginates backward via `endTime`
    (verified live: the boundary is exact -- the bar AT endTime is
    excluded, so re-using the prior page's own oldest `time` as the next
    page's `endTime` produces no duplicates and no gaps) until
    `target_bars` raw bars are assembled, a page comes back shorter than
    the requested page size (history exhausted), or a page fails (partial
    results are kept, never discarded -- real, already-fetched bars are
    worth more than an all-or-nothing retry). Returns ascending by time.
    Never raises -- a total failure returns []."""
    bitunix_symbol = (symbol or "").replace("/", "").upper()
    page_size = 200  # Bitunix's own documented max per request
    all_rows: List[Dict[str, Any]] = []
    end_time_ms: Optional[int] = None
    try:
        async with aiohttp.ClientSession() as session:
            while len(all_rows) < target_bars:
                page = await _bitunix_kline_page(session, bitunix_symbol, interval, page_size, end_time_ms)
                if not page:
                    break
                all_rows.extend(page)
                oldest_ms = int(page[-1]["time"])
                if end_time_ms is not None and oldest_ms >= end_time_ms:
                    break  # safety: never spin if the exchange doesn't move backward
                end_time_ms = oldest_ms
                if len(page) < page_size:
                    break  # short page -- history exhausted
    except Exception as e:
        print(f"[{log_tag}] fetch failed: {e}")
    if not all_rows:
        return []
    seen_ms = set()
    result = []
    for r in all_rows:
        ms = int(r["time"])
        if ms in seen_ms:
            continue
        seen_ms.add(ms)
        result.append({
            "time": ms // 1000,
            "open": float(r["open"]), "high": float(r["high"]),
            "low": float(r["low"]), "close": float(r["close"]),
            "volume": float(r["baseVol"]),
        })
    result.sort(key=lambda c: c["time"])  # descending -> ascending
    return result


async def fetch_bitunix_5m(symbol: str, target_bars: int = 1500) -> List[Dict[str, Any]]:
    """Bitunix 5m candles. Core Switch reads the last close as its entry price."""
    return await _fetch_bitunix_candles(symbol, "5m", target_bars, "BITUNIX_5M")


async def fetch_bitunix_daily(symbol: str, target_bars: int = 300) -> List[Dict[str, Any]]:
    """Bitunix daily candles (MetaSignals triage)."""
    return await _fetch_bitunix_candles(symbol, "1d", target_bars, "BITUNIX_DAILY")


async def fetch_bitunix_4h(symbol: str, target_bars: int = 900) -> List[Dict[str, Any]]:
    """Bitunix 4h candles (MetaSignals triage, incl. its BBWP read)."""
    result = await _fetch_bitunix_candles(symbol, "4h", target_bars, "BITUNIX_4H")
    if len(result) < BITUNIX_BBWP_MIN_BARS:
        print(f"[BITUNIX_4H] only {len(result)} bars fetched (need {BITUNIX_BBWP_MIN_BARS} for BBWP) -- "
              f"BBWP will stay undefined this poll")
    return result


async def fetch_bitunix_interval(symbol: str, interval: str, target_bars: int = 300) -> List[Dict[str, Any]]:
    """Bitunix candles for any interval, by the API's lowercase string
    ("1d", "2h", "12h"). Core Switch's daily signal and the MetaSignals BBWP
    exhaustion watcher read this."""
    return await _fetch_bitunix_candles(symbol, interval, target_bars, f"BITUNIX_{interval.upper()}")
