# core_switch_market.py
# ==============================================================================
# CORE SWITCH -- market data: completed BTCUSDT daily closes from Bitunix's
# public kline endpoint (the same source as the Brain's forward log,
# forward_track.py). Reuses market_data.fetch_bitunix_interval() (paginated,
# never raises, returns ascending candles) and confirmed_closes() (strips a
# still-forming bar). Never persists anything.
# ==============================================================================

from __future__ import annotations

import datetime
import time
from typing import List, Optional, Tuple

import market_data

SYMBOL = "BTCUSDT"
_DAY_SECONDS = 86400


def candles_to_closes(candles, now_ts: Optional[float] = None) -> List[Tuple[datetime.date, float]]:
    confirmed = market_data.confirmed_closes(candles, _DAY_SECONDS, now_ts=now_ts)
    out = []
    for c in confirmed:
        d = datetime.datetime.fromtimestamp(int(c["time"]), tz=datetime.timezone.utc).date()
        out.append((d, float(c["close"])))
    return out


async def fetch_completed_daily_closes(target_bars: int = 120, now_ts: Optional[float] = None) -> List[Tuple[datetime.date, float]]:
    candles = await market_data.fetch_bitunix_interval(SYMBOL, "1d", target_bars=target_bars)
    return candles_to_closes(candles, now_ts=now_ts if now_ts is not None else time.time())
