from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np

from core.models import Candle, MarketTick
from data.provider import MarketDataProvider, TF_SECONDS


def _bucket_start(dt_utc: datetime, timeframe: str) -> datetime:
    if timeframe == "W1":
        monday = dt_utc - timedelta(days=dt_utc.weekday())
        return monday.replace(hour=0, minute=0, second=0, microsecond=0)
    if timeframe == "D1":
        return dt_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    step = TF_SECONDS[timeframe]
    epoch = int(dt_utc.timestamp())
    return datetime.fromtimestamp((epoch // step) * step, tz=timezone.utc)


def _resample_candles(base: List[Candle], target_tf: str, now_utc: datetime) -> List[Candle]:
    """Exact OHLCV aggregation from a finer timeframe into `target_tf`."""
    if not base:
        return []
    step = TF_SECONDS[target_tf]
    buckets: Dict[datetime, List[Candle]] = {}
    for c in base:
        b = _bucket_start(c.time_utc, target_tf)
        buckets.setdefault(b, []).append(c)

    out: List[Candle] = []
    for b_start in sorted(buckets.keys()):
        grp = buckets[b_start]
        b_close = b_start + timedelta(seconds=step)
        out.append(
            Candle(
                time_utc=b_start,
                close_time_utc=b_close,
                open=grp[0].open,
                high=max(x.high for x in grp),
                low=min(x.low for x in grp),
                close=grp[-1].close,
                volume=sum(x.volume for x in grp),
                is_closed=(b_close <= now_utc),
            )
        )
    return out


class MockMarketDataProvider(MarketDataProvider):
    """
    Correlated multi-timeframe simulator:
    Generates ONE unified price series per asset and resamples M3 -> M5 -> M15 -> H1 -> H4 -> D1 -> W1
    so every candle, structure pivot, and FVG aligns across timeframes exactly like a real broker feed.
    """

    BASE_PRICES = {
        "EURUSD": (1.08600, 0.00008, 0.00110, 5),
        "GBPUSD": (1.27400, 0.00011, 0.00140, 5),
        "XAUUSD": (2645.00, 0.20, 6.00, 2),
        "NQ": (21450.00, 1.25, 42.00, 2),
        "ES": (6050.00, 0.50, 11.00, 2),
    }

    def __init__(self, ref_utc: Optional[datetime] = None) -> None:
        self._fixed_ref_utc = ref_utc
        self._connected = True
        self._custom_ticks: Dict[str, MarketTick] = {}
        self._custom_candles: Dict[Tuple[str, str], List[Candle]] = {}
        self._unified_cache: Dict[str, Dict[str, List[Candle]]] = {}
        self._live_price: Dict[str, float] = {}
        self._step: Dict[str, int] = {}

    def _now(self) -> datetime:
        return self._fixed_ref_utc or datetime.now(timezone.utc)

    def connect(self) -> bool:
        self._connected = True
        return True

    def is_connected(self) -> bool:
        return self._connected

    def disconnect(self) -> None:
        self._connected = False

    def set_tick(self, canonical: str, price: float, time_utc: Optional[datetime] = None, spread: Optional[float] = None) -> None:
        _, def_sp, _, digits = self.BASE_PRICES.get(canonical, (1.0, 0.0001, 0.001, 5))
        sp = def_sp if spread is None else spread
        self._custom_ticks[canonical] = MarketTick(canonical, time_utc or self._now(), price, price + sp, sp, price, digits)

    def set_candles(self, canonical: str, timeframe: str, candles: List[Candle]) -> None:
        self._custom_candles[(canonical, timeframe)] = candles

    def resolve_symbol(self, canonical: str, aliases: List[str]) -> Optional[str]:
        return aliases[0] if aliases else canonical

    def _ensure_unified(self, canonical: str) -> Dict[str, List[Candle]]:
        if canonical in self._unified_cache:
            return self._unified_cache[canonical]

        base, _, amp, digits = self.BASE_PRICES.get(canonical, (1.0, 0.0001, 0.001, 5))
        now = self._now()
        rng = np.random.default_rng(abs(hash(f"unified_{canonical}")) % (2**32))

        # 1. Build 10 days of M3 candles (4,800 bars) anchored right up to `now`
        m3_step = 180
        m3_count = 4800
        end_m3 = _bucket_start(now, "M3")
        start_m3 = end_m3 - timedelta(seconds=m3_step * (m3_count - 1))

        # Small M3 moves + two realistic institutional surges so H4 and H1 FVGs form naturally
        m3_vol = amp * 0.10
        moves = rng.normal(amp * 0.0015, m3_vol, size=m3_count)

        # Bullish H4 displacement ~20 hours ago (80 M3 bars) -> creates a clean H4 FVG + H1 context
        h4_imp_start = m3_count - 400
        moves[h4_imp_start: h4_imp_start + 80] = rng.normal(amp * 0.045, m3_vol * 0.25, size=80)

        # Bullish H1 displacement ~5 hours ago (20 M3 bars) -> creates a clean H1 FVG near current price
        h1_imp_start = m3_count - 100
        moves[h1_imp_start: h1_imp_start + 20] = rng.normal(amp * 0.095, m3_vol * 0.20, size=20)
        # Gentle pullback over the final 3 hours toward the H1 FVG
        moves[m3_count - 60:] = rng.normal(-amp * 0.015, m3_vol * 0.45, size=60)

        closes_rel = np.cumsum(moves)
        # Shift entire series so final bar lands right at `base`
        shift = base - closes_rel[-1]
        closes_arr = closes_rel + shift
        opens_arr = np.empty_like(closes_arr)
        opens_arr[0] = closes_arr[0] - moves[0]
        opens_arr[1:] = closes_arr[:-1]

        wicks_up = np.abs(rng.normal(0.0, m3_vol * 0.35, size=m3_count))
        wicks_dn = np.abs(rng.normal(0.0, m3_vol * 0.35, size=m3_count))
        highs_arr = np.maximum(opens_arr, closes_arr) + wicks_up
        lows_arr = np.minimum(opens_arr, closes_arr) - wicks_dn

        m3_bars: List[Candle] = []
        for k in range(m3_count):
            t0 = start_m3 + timedelta(seconds=m3_step * k)
            t1 = t0 + timedelta(seconds=m3_step)
            m3_bars.append(
                Candle(
                    time_utc=t0,
                    close_time_utc=t1,
                    open=round(float(opens_arr[k]), digits),
                    high=round(float(highs_arr[k]), digits),
                    low=round(float(lows_arr[k]), digits),
                    close=round(float(closes_arr[k]), digits),
                    volume=100.0,
                    is_closed=(t1 <= now),
                )
            )

        # 2. Build a 410-day H4 prefix stitched seamlessly to `m3_bars[0].open` (for W1 & D1 history)
        h4_step = 14400
        h4_pre_count = 410 * 6
        first_h4_of_m3 = _bucket_start(start_m3, "H4")
        h4_vol = amp * 0.75
        pre_moves = rng.normal(amp * 0.01, h4_vol, size=h4_pre_count)
        pre_closes_rel = np.cumsum(pre_moves)
        pre_shift = m3_bars[0].open - pre_closes_rel[-1]
        pre_c = pre_closes_rel + pre_shift
        pre_o = np.empty_like(pre_c)
        pre_o[0] = pre_c[0] - pre_moves[0]
        pre_o[1:] = pre_c[:-1]
        pre_h = np.maximum(pre_o, pre_c) + np.abs(rng.normal(0.0, h4_vol * 0.35, size=h4_pre_count))
        pre_l = np.minimum(pre_o, pre_c) - np.abs(rng.normal(0.0, h4_vol * 0.35, size=h4_pre_count))

        h4_prefix: List[Candle] = []
        for k in range(h4_pre_count):
            t0 = first_h4_of_m3 - timedelta(seconds=h4_step * (h4_pre_count - k))
            t1 = t0 + timedelta(seconds=h4_step)
            h4_prefix.append(
                Candle(t0, t1, round(float(pre_o[k]), digits), round(float(pre_h[k]), digits), round(float(pre_l[k]), digits), round(float(pre_c[k]), digits), 400.0, True)
            )

        # 3. Aggregate bottom-up so EVERY timeframe matches candle-for-candle
        m5_bars = _resample_candles(m3_bars, "M5", now)
        m15_bars = _resample_candles(m3_bars, "M15", now)
        h1_bars = _resample_candles(m3_bars, "H1", now)
        h4_recent = _resample_candles(m3_bars, "H4", now)
        h4_full = h4_prefix + h4_recent
        d1_full = _resample_candles(h4_full, "D1", now)
        w1_full = _resample_candles(d1_full, "W1", now)

        cache = {
            "M3": m3_bars,
            "M5": m5_bars,
            "M15": m15_bars,
            "H1": h1_bars,
            "H4": h4_full,
            "D1": d1_full,
            "W1": w1_full,
        }
        self._unified_cache[canonical] = cache
        self._live_price[canonical] = m3_bars[-1].close
        self._step[canonical] = 0
        return cache

    def get_latest_tick(self, canonical: str, price_convention: str = "BID") -> Optional[MarketTick]:
        if not self._connected:
            return None
        if canonical in self._custom_ticks:
            return self._custom_ticks[canonical]

        cache = self._ensure_unified(canonical)
        _, sp, amp, digits = self.BASE_PRICES.get(canonical, (1.0, 0.0001, 0.001, 5))
        step = self._step.get(canonical, 0) + 1
        self._step[canonical] = step

        anchor_px = cache["M3"][-1].open
        px = round(anchor_px + amp * 0.25 * float(np.sin(step * 0.14)), digits)
        self._live_price[canonical] = px

        # Keep the forming candle synchronized across EVERY timeframe
        for tf, bars in cache.items():
            if bars:
                last = bars[-1]
                last.close = px
                last.high = max(last.high, px)
                last.low = min(last.low, px)

        return MarketTick(canonical, self._now(), px, round(px + sp, digits), sp, px, digits)

    def get_recent_ticks(self, canonical: str, since_utc: datetime, price_convention: str = "BID") -> List[MarketTick]:
        tk = self.get_latest_tick(canonical, price_convention)
        return [tk] if tk else []

    def get_candles(self, canonical: str, timeframe: str, count: int = 200) -> List[Candle]:
        if not self._connected:
            return []
        if (canonical, timeframe) in self._custom_candles:
            return self._custom_candles[(canonical, timeframe)][-count:]
        cache = self._ensure_unified(canonical)
        return cache.get(timeframe, [])[-count:]