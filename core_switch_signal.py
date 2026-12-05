# core_switch_signal.py
# ==============================================================================
# CORE SWITCH -- the signal, pure functions only (no I/O).
#
# Spec: Kabroda AI Brain repo ANDY/BTC_CORE_SWITCH_GO_LIVE_SPEC.md section 2.
# Mode for UTC day D = UP if close(D-1) > the simple average of the 50 daily
# closes ending at D-1, else FLAT. Identical to the Brain's tested rule
# (btc_research/regime_system/core_switch.py run(): up_prev =
# (close > sma).shift(1)) and its forward log (forward_track.py).
# Fails safe: missing D-1, fewer than 50 closes, or a gap in the 50 days
# -> mode None (the engine then does nothing). Never trades on partial data.
# ==============================================================================

from __future__ import annotations

import datetime
from typing import Dict, List, Optional, Sequence, Tuple

SMA_DAYS = 50


def evaluate(closes: Sequence[Tuple[datetime.date, float]], day: datetime.date, n: int = SMA_DAYS) -> Dict[str, object]:
    """closes: COMPLETED UTC daily closes as (date, close), any order.
    Returns {"mode": "UP"|"FLAT"|None, "close_prev", "sma_prev", "reason"}."""
    by_day = {d: float(c) for d, c in closes}
    prev = day - datetime.timedelta(days=1)
    if prev not in by_day:
        return {"mode": None, "close_prev": None, "sma_prev": None,
                "reason": f"no completed close for {prev.isoformat()} yet"}
    window: List[float] = []
    for i in range(n):
        d = prev - datetime.timedelta(days=i)
        if d not in by_day:
            return {"mode": None, "close_prev": by_day[prev], "sma_prev": None,
                    "reason": f"missing daily close for {d.isoformat()} inside the {n}-day window"}
        window.append(by_day[d])
    sma = sum(window) / n
    close_prev = by_day[prev]
    mode = "UP" if close_prev > sma else "FLAT"
    return {"mode": mode, "close_prev": close_prev, "sma_prev": sma,
            "reason": f"close {close_prev:.1f} {'>' if mode == 'UP' else '<='} {n}-day average {sma:.1f}"}


def action_for(prev_mode: Optional[str], mode: Optional[str]) -> str:
    """The only orders Core Switch ever places: on a mode change."""
    if mode is None:
        return "NONE"
    held_long = prev_mode == "UP"
    if mode == "UP" and not held_long:
        return "ENTER_LONG"
    if mode == "FLAT" and held_long:
        return "EXIT_LONG"
    return "HOLD"


def mark_equity(book_equity: float, qty: Optional[float], entry_price: Optional[float], price: float) -> float:
    """Book equity marked to a price: realized book plus the open long's PnL."""
    if qty and entry_price:
        return book_equity + qty * (price - entry_price)
    return book_equity


def drawdown_breached(mark: float, high_water: Optional[float], pause_pct: float) -> bool:
    return bool(high_water) and mark < (1.0 - pause_pct) * high_water
