from dataclasses import dataclass
from typing import Dict, List, Tuple

from core.models import Candle, StructureBias, StructureSnapshot


@dataclass
class ConfirmedPivot:
    index: int
    kind: str
    price: float
    formed_utc: object
    confirmed_utc: object


def detect_confirmed_pivots(candles: List[Candle], left: int = 3, right: int = 3) -> List[ConfirmedPivot]:
    closed = [c for c in candles if c.is_closed]
    n = len(closed)
    pivots: List[ConfirmedPivot] = []
    if n < left + right + 1:
        return pivots
    for i in range(left + right, n):
        p = i - right
        win = closed[p - left: i + 1]
        if closed[p].high == max(c.high for c in win):
            pivots.append(ConfirmedPivot(p, "HIGH", closed[p].high, closed[p].time_utc, closed[i].close_time_utc))
        if closed[p].low == min(c.low for c in win):
            pivots.append(ConfirmedPivot(p, "LOW", closed[p].low, closed[p].time_utc, closed[i].close_time_utc))
    return pivots


def analyze_timeframe_structure(
    timeframe: str, candles: List[Candle], left: int = 3, right: int = 3, enable_choch: bool = True
) -> Tuple[StructureSnapshot, List[ConfirmedPivot]]:
    closed = [c for c in candles if c.is_closed]
    if len(closed) < left + right + 5:
        return StructureSnapshot(timeframe, StructureBias.INSUFFICIENT_DATA, "NONE", "INSUFFICIENT", None, None, "Insufficient closed candles"), []

    pivots = detect_confirmed_pivots(closed, left=left, right=right)
    hi_pivs = [p for p in pivots if p.kind == "HIGH"]
    lo_pivs = [p for p in pivots if p.kind == "LOW"]
    if not hi_pivs or not lo_pivs:
        return StructureSnapshot(timeframe, StructureBias.NEUTRAL, "CONSOLIDATION", "NO_SWINGS", None, None, "No confirmed swing pair"), pivots

    last_h, last_l = hi_pivs[-1].price, lo_pivs[-1].price
    seq = "MIXED"
    if len(hi_pivs) >= 2 and len(lo_pivs) >= 2:
        hh, hl = hi_pivs[-1].price > hi_pivs[-2].price, lo_pivs[-1].price > lo_pivs[-2].price
        lh, ll = hi_pivs[-1].price < hi_pivs[-2].price, lo_pivs[-1].price < lo_pivs[-2].price
        seq = "HH+HL" if (hh and hl) else ("LH+LL" if (lh and ll) else ("EXPANSION_CONFLICT" if (hh and ll) else ("CONSOLIDATION" if (lh and hl) else "MIXED")))

    cur_bias, last_event = StructureBias.NEUTRAL, "CONSOLIDATION"
    evidence = f"Sequence={seq}; last_SH={last_h}, last_SL={last_l}"
    hi_seen: List[ConfirmedPivot] = []
    lo_seen: List[ConfirmedPivot] = []
    p_idx = 0

    for c in closed:
        while p_idx < len(pivots) and pivots[p_idx].confirmed_utc <= c.close_time_utc:
            pv = pivots[p_idx]
            (hi_seen if pv.kind == "HIGH" else lo_seen).append(pv)
            p_idx += 1
        if hi_seen and c.close > hi_seen[-1].price:
            was_bear = cur_bias == StructureBias.BEARISH
            last_event = ("CHOCH_BULL" if enable_choch else "MSS_BULL") if was_bear else "BOS_BULL"
            cur_bias = StructureBias.BULLISH
            evidence = f"{last_event}: closed {c.close} > SH {hi_seen[-1].price} at {c.close_time_utc.strftime('%Y-%m-%d %H:%M UTC')}"
        elif lo_seen and c.close < lo_seen[-1].price:
            was_bull = cur_bias == StructureBias.BULLISH
            last_event = ("CHOCH_BEAR" if enable_choch else "MSS_BEAR") if was_bull else "BOS_BEAR"
            cur_bias = StructureBias.BEARISH
            evidence = f"{last_event}: closed {c.close} < SL {lo_seen[-1].price} at {c.close_time_utc.strftime('%Y-%m-%d %H:%M UTC')}"

    if cur_bias == StructureBias.NEUTRAL:
        cur_bias = StructureBias.BULLISH if seq == "HH+HL" else (StructureBias.BEARISH if seq == "LH+LL" else StructureBias.NEUTRAL)

    return StructureSnapshot(timeframe, cur_bias, last_event, seq, last_h, last_l, evidence), pivots


def summarize_directional_context(
    w1_s: StructureSnapshot, d1_s: StructureSnapshot, h4_s: StructureSnapshot, h1_s: StructureSnapshot,
    w1_candle_dir: str, d1_candle_dir: str,
) -> Dict[str, str]:
    h4, h1 = h4_s.bias, h1_s.bias
    if h4 == StructureBias.BULLISH and h1 == StructureBias.BULLISH:
        alignment, summary = "ALIGNED_BULLISH", "Bullish H4 and H1 aligned"
    elif h4 == StructureBias.BEARISH and h1 == StructureBias.BEARISH:
        alignment, summary = "ALIGNED_BEARISH", "Bearish H4 and H1 aligned"
    elif h4 == StructureBias.BULLISH and h1 == StructureBias.BEARISH:
        alignment, summary = "CONFLICTING_PULLBACK", "Bullish H4 with H1 bearish retracement"
    elif h4 == StructureBias.BEARISH and h1 == StructureBias.BULLISH:
        alignment, summary = "CONFLICTING_PULLBACK", "Bearish H4 with H1 bullish retracement"
    elif h4 in (StructureBias.NEUTRAL, StructureBias.INSUFFICIENT_DATA) and h1 in (StructureBias.BULLISH, StructureBias.BEARISH):
        alignment, summary = "MIXED_HTF", f"Neutral H4 with {h1.value.lower()} H1 structure"
    else:
        alignment, summary = "NEUTRAL_OR_CONFLICT", f"Mixed/neutral intraday structure (H4={h4.value}, H1={h1.value})"

    return {
        "alignment": alignment,
        "summary": summary,
        "macro_note": f"Macro: W1 candle {w1_candle_dir.lower()} ({w1_s.bias.value}), D1 candle {d1_candle_dir.lower()} ({d1_s.bias.value})",
    }