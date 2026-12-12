from typing import List

from core.models import Candle, CandleContextSummary


def compute_candle_context(
    timeframe: str,
    candles: List[Candle],
    current_price: float,
    eq_tolerance_pct: float = 5.0,
) -> CandleContextSummary:
    if not candles:
        return CandleContextSummary(
            timeframe, f"Developing {timeframe} Candle", 0.0, 0.0, 0.0, current_price,
            "UNKNOWN", "UNKNOWN", True, 0.0, 0.0, 0.0, 0.0, None, "UNKNOWN", False,
        )

    cur = candles[-1]
    prev_closed = [c for c in candles[:-1] if c.is_closed]
    prev = prev_closed[-1] if prev_closed else None

    hi = max(cur.high, current_price)
    lo = min(cur.low, current_price)
    mid = (hi + lo) / 2.0
    rng = hi - lo

    if rng > 1e-12:
        pos_pct = round(100.0 * (current_price - lo) / rng, 2)
        if abs(pos_pct - 50.0) <= eq_tolerance_pct:
            zone_pos = "EQUILIBRIUM"
        elif pos_pct < 50.0:
            zone_pos = "DISCOUNT"
        else:
            zone_pos = "PREMIUM"
    else:
        pos_pct = None
        zone_pos = "EQUILIBRIUM"

    prev_dir = "UNKNOWN"
    if prev is not None:
        prev_dir = "BULLISH" if prev.close > prev.open else ("BEARISH" if prev.close < prev.open else "DOJI")
    form_dir = "BULLISH" if current_price > cur.open else ("BEARISH" if current_price < cur.open else "FLAT")

    return CandleContextSummary(
        timeframe=timeframe,
        reference_range_label=f"Developing {timeframe} Range ({cur.time_utc.strftime('%Y-%m-%d %H:%M UTC')})",
        open=cur.open, high=hi, low=lo, current_price=current_price,
        prev_closed_direction=prev_dir, forming_direction=form_dir,
        is_forming_provisional=(not cur.is_closed), midpoint=mid,
        distance_from_open=current_price - cur.open,
        distance_from_high=hi - current_price, distance_from_low=current_price - lo,
        range_position_pct=pos_pct, zone_position=zone_pos, data_available=True,
    )