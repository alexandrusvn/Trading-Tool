import hashlib
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import numpy as np

from core.models import Candle, FVGZone, ZoneState


def compute_atr(candles: List[Candle], period: int = 14) -> List[float]:
    if not candles:
        return []
    trs = [candles[0].high - candles[0].low]
    for i in range(1, len(candles)):
        c, prev = candles[i], candles[i - 1]
        trs.append(max(c.high - c.low, abs(c.high - prev.close), abs(c.low - prev.close)))
    return [float(np.mean(trs[max(0, i - period + 1): i + 1])) for i in range(len(trs))]


def make_zone_id(asset: str, timeframe: str, direction: str, formed_utc: datetime) -> str:
    raw = f"{asset}|{timeframe}|{direction}|{int(formed_utc.timestamp())}"
    return f"FVG_{asset}_{timeframe}_{direction[0]}_{hashlib.sha1(raw.encode()).hexdigest()[:8].upper()}"


def detect_and_update_fvgs(
    asset: str,
    timeframe: str,
    candles: List[Candle],
    current_price: float,
    existing_zones: Dict[str, FVGZone],
    min_atr_ratio: float = 0.10,
    max_age_hours: int = 72,
    invalidation_requires_close: bool = True,
    approaching_atr_dist: float = 0.25,
    now_utc: Optional[datetime] = None,
) -> List[FVGZone]:
    closed = [c for c in candles if c.is_closed]
    if len(closed) < 4:
        return list(existing_zones.values())

    atrs = compute_atr(closed, period=14)
    latest_atr = max(atrs[-1], 1e-9)
    ref_now = now_utc or closed[-1].close_time_utc
    cutoff = ref_now - timedelta(hours=max_age_hours)
    detected: Dict[str, FVGZone] = {}

    for i in range(2, len(closed)):
        c0, c2 = closed[i - 2], closed[i]
        if c2.close_time_utc < cutoff:
            continue
        atr_i = max(atrs[i - 1], 1e-9)
        direction = upper = lower = None
        if c2.low > c0.high:
            direction, lower, upper = "BULLISH", c0.high, c2.low
        elif c2.high < c0.low:
            direction, lower, upper = "BEARISH", c2.high, c0.low
        if direction is None:
            continue

        gap = upper - lower
        ratio = gap / atr_i
        if ratio < min_atr_ratio:
            continue

        zid = make_zone_id(asset, timeframe, direction, c2.close_time_utc)
        proximal = upper if direction == "BULLISH" else lower
        distal = lower if direction == "BULLISH" else upper
        prev = existing_zones.get(zid)

        zone = FVGZone(
            zone_id=zid, asset=asset, timeframe=timeframe, direction=direction,
            upper=upper, lower=lower, ce_50=(upper + lower) / 2.0,
            proximal=proximal, distal=distal, gap_size=gap, atr_ratio=round(ratio, 3),
            formed_at_utc=c2.close_time_utc,
            is_watched=prev.is_watched if prev else False,
            alert_enabled=prev.alert_enabled if prev else True,
            first_touch_notified=prev.first_touch_notified if prev else False,
            price_currently_inside=prev.price_currently_inside if prev else False,
            touch_count=prev.touch_count if prev else 0,
            last_touch_utc=prev.last_touch_utc if prev else None,
        )

        max_pen, invalidated, hist_touches, last_t = 0.0, False, 0, zone.last_touch_utc
        for j in range(i + 1, len(closed)):
            bar = closed[j]
            if direction == "BULLISH":
                if bar.low <= upper:
                    pen = min(1.0, max(0.0, (upper - bar.low) / max(gap, 1e-9)))
                    if pen > 0:
                        hist_touches += 1
                        last_t = bar.close_time_utc
                    max_pen = max(max_pen, pen)
                if (invalidation_requires_close and bar.close < distal) or (not invalidation_requires_close and bar.low < distal):
                    invalidated = True
                    break
            else:
                if bar.high >= lower:
                    pen = min(1.0, max(0.0, (bar.high - lower) / max(gap, 1e-9)))
                    if pen > 0:
                        hist_touches += 1
                        last_t = bar.close_time_utc
                    max_pen = max(max_pen, pen)
                if (invalidation_requires_close and bar.close > distal) or (not invalidation_requires_close and bar.high > distal):
                    invalidated = True
                    break

        zone.mitigation_pct = round(max_pen * 100.0, 1)
        zone.touch_count = max(zone.touch_count, hist_touches)
        zone.last_touch_utc = last_t
        dist = 0.0 if (lower <= current_price <= upper) else min(abs(current_price - upper), abs(current_price - lower))
        zone.distance_from_price = dist

        if invalidated:
            zone.state = ZoneState.INVALIDATED
        elif max_pen >= 0.999:
            zone.state = ZoneState.FULLY_MITIGATED
        elif max_pen >= 0.50:
            zone.state = ZoneState.CE_REACHED
        elif max_pen > 0.0:
            zone.state = ZoneState.PARTIALLY_MITIGATED
        elif dist <= approaching_atr_dist * latest_atr:
            zone.state = ZoneState.APPROACHING
        else:
            zone.state = ZoneState.ACTIVE_UNTOUCHED

        detected[zid] = zone

    return sorted(detected.values(), key=lambda z: (z.state == ZoneState.INVALIDATED, z.distance_from_price))