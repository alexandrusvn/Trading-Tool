from datetime import datetime
from typing import Dict, List, Optional, Tuple

from core.clock import NY_TZ, get_trading_day_ny
from core.models import (
    Candle,
    CandleContextSummary,
    ChecklistStatus,
    MarketLevel,
    StructureBias,
    StructureSnapshot,
)


def compute_session_ranges_and_levels(
    asset: str,
    w1: List[Candle], d1: List[Candle], h4: List[Candle], h1: List[Candle], m15: List[Candle],
    current_price: float, now_utc: datetime,
) -> Tuple[List[MarketLevel], Dict[str, ChecklistStatus]]:
    levels: List[MarketLevel] = []
    sweep_flags: Dict[str, ChecklistStatus] = {
        "asian_high_swept": ChecklistStatus.UNKNOWN,
        "asian_low_swept": ChecklistStatus.UNKNOWN,
        "london_high_swept": ChecklistStatus.UNKNOWN,
        "london_low_swept": ChecklistStatus.UNKNOWN,
        "pdh_swept": ChecklistStatus.UNKNOWN,
        "pdl_swept": ChecklistStatus.UNKNOWN,
    }

    closed_w1 = [c for c in w1 if c.is_closed]
    closed_d1 = [c for c in d1 if c.is_closed]
    closed_h4 = [c for c in h4 if c.is_closed]
    closed_h1 = [c for c in h1 if c.is_closed]
    cur_d1 = d1[-1] if d1 else None
    cur_w1 = w1[-1] if w1 else None

    if cur_w1:
        levels.append(MarketLevel(f"{asset}_WO", asset, "WEEKLY_OPEN", "Weekly Open", cur_w1.open, timeframe="W1"))
    if closed_w1:
        pw = closed_w1[-1]
        levels.append(MarketLevel(f"{asset}_PWH", asset, "PWH", "Previous Weekly High (PWH)", pw.high, timeframe="W1"))
        levels.append(MarketLevel(f"{asset}_PWL", asset, "PWL", "Previous Weekly Low (PWL)", pw.low, timeframe="W1"))

    if cur_d1:
        levels.append(MarketLevel(f"{asset}_DO", asset, "DAILY_OPEN", "Daily Open", cur_d1.open, timeframe="D1"))
    if closed_d1:
        pd_bar = closed_d1[-1]
        pdh_sw = bool(cur_d1 and max(cur_d1.high, current_price) > pd_bar.high)
        pdl_sw = bool(cur_d1 and min(cur_d1.low, current_price) < pd_bar.low)
        sweep_flags["pdh_swept"] = ChecklistStatus.TRUE if pdh_sw else ChecklistStatus.FALSE
        sweep_flags["pdl_swept"] = ChecklistStatus.TRUE if pdl_sw else ChecklistStatus.FALSE
        levels.append(MarketLevel(f"{asset}_PDH", asset, "PDH", "Previous Daily High (PDH)", pd_bar.high, timeframe="D1", swept=pdh_sw, alert_enabled=True))
        levels.append(MarketLevel(f"{asset}_PDL", asset, "PDL", "Previous Daily Low (PDL)", pd_bar.low, timeframe="D1", swept=pdl_sw, alert_enabled=True))

    if closed_h4:
        crt4 = closed_h4[-1]
        levels.append(MarketLevel(f"{asset}_H4_CRT_H", asset, "H4_CRT_HIGH", "H4 CRT High", crt4.high, timeframe="H4", alert_enabled=True))
        levels.append(MarketLevel(f"{asset}_H4_CRT_L", asset, "H4_CRT_LOW", "H4 CRT Low", crt4.low, timeframe="H4", alert_enabled=True))
        levels.append(MarketLevel(f"{asset}_H4_CRT_EQ", asset, "H4_CRT_EQ", "H4 CRT Equilibrium", (crt4.high + crt4.low) / 2.0, timeframe="H4"))

    if closed_h1:
        crt1 = closed_h1[-1]
        levels.append(MarketLevel(f"{asset}_H1_CRT_H", asset, "H1_CRT_HIGH", "H1 CRT High", crt1.high, timeframe="H1"))
        levels.append(MarketLevel(f"{asset}_H1_CRT_L", asset, "H1_CRT_LOW", "H1 CRT Low", crt1.low, timeframe="H1"))

    intraday = m15 if len(m15) >= 20 else h1
    today_ny = get_trading_day_ny(now_utc)
    asia_bars = [c for c in intraday if get_trading_day_ny(c.time_utc) == today_ny and c.time_utc.astimezone(NY_TZ).hour >= 20]
    post_asia = [c for c in intraday if get_trading_day_ny(c.time_utc) == today_ny and c.time_utc.astimezone(NY_TZ).hour < 18]
    london_bars = [c for c in intraday if get_trading_day_ny(c.time_utc) == today_ny and 2 <= c.time_utc.astimezone(NY_TZ).hour < 5]
    post_london = [c for c in intraday if get_trading_day_ny(c.time_utc) == today_ny and 5 <= c.time_utc.astimezone(NY_TZ).hour < 18]

    if asia_bars:
        a_hi, a_lo = max(c.high for c in asia_bars), min(c.low for c in asia_bars)
        hi_sw = any(c.high > a_hi for c in post_asia) or current_price > a_hi
        lo_sw = any(c.low < a_lo for c in post_asia) or current_price < a_lo
        sweep_flags["asian_high_swept"] = ChecklistStatus.TRUE if hi_sw else ChecklistStatus.FALSE
        sweep_flags["asian_low_swept"] = ChecklistStatus.TRUE if lo_sw else ChecklistStatus.FALSE
        levels.append(MarketLevel(f"{asset}_ASIA_H", asset, "ASIAN_HIGH", "Asian Session High", a_hi, timeframe="M15", swept=hi_sw, alert_enabled=True))
        levels.append(MarketLevel(f"{asset}_ASIA_L", asset, "ASIAN_LOW", "Asian Session Low", a_lo, timeframe="M15", swept=lo_sw, alert_enabled=True))

    if london_bars and now_utc.astimezone(NY_TZ).hour >= 5:
        l_hi, l_lo = max(c.high for c in london_bars), min(c.low for c in london_bars)
        lhi_sw = any(c.high > l_hi for c in post_london) or current_price > l_hi
        llo_sw = any(c.low < l_lo for c in post_london) or current_price < l_lo
        sweep_flags["london_high_swept"] = ChecklistStatus.TRUE if lhi_sw else ChecklistStatus.FALSE
        sweep_flags["london_low_swept"] = ChecklistStatus.TRUE if llo_sw else ChecklistStatus.FALSE
        levels.append(MarketLevel(f"{asset}_LON_H", asset, "LONDON_HIGH", "London Session High", l_hi, timeframe="M15", swept=lhi_sw, alert_enabled=True))
        levels.append(MarketLevel(f"{asset}_LON_L", asset, "LONDON_LOW", "London Session Low", l_lo, timeframe="M15", swept=llo_sw, alert_enabled=True))

    return levels, sweep_flags


def build_automatic_checklist(
    w1_ctx: CandleContextSummary, d1_ctx: CandleContextSummary,
    w1_s: StructureSnapshot, d1_s: StructureSnapshot, h4_s: StructureSnapshot, h1_s: StructureSnapshot,
    bias_summary: Dict[str, str], h1_fvg_reached: bool, h4_fvg_reached: bool,
    is_first_mitigation: Optional[bool], sweep_flags: Dict[str, ChecklistStatus],
    session_label: str, crt_summary: str,
) -> Dict[str, str]:
    def _above_open(ctx: CandleContextSummary) -> str:
        if not ctx.data_available:
            return ChecklistStatus.UNKNOWN.value
        return ChecklistStatus.TRUE.value if ctx.current_price > ctx.open else ChecklistStatus.FALSE.value

    def _struct(s: StructureSnapshot) -> str:
        return ChecklistStatus.UNKNOWN.value if s.bias == StructureBias.INSUFFICIENT_DATA else s.bias.value

    return {
        "weekly_candle_above_open": _above_open(w1_ctx),
        "weekly_candle_direction": w1_ctx.forming_direction if w1_ctx.data_available else ChecklistStatus.UNKNOWN.value,
        "daily_candle_above_open": _above_open(d1_ctx),
        "daily_candle_direction": d1_ctx.forming_direction if d1_ctx.data_available else ChecklistStatus.UNKNOWN.value,
        "weekly_structure": _struct(w1_s),
        "daily_structure": _struct(d1_s),
        "h4_structure": _struct(h4_s),
        "h1_structure": _struct(h1_s),
        "daily_premium_discount": d1_ctx.zone_position if d1_ctx.data_available else ChecklistStatus.UNKNOWN.value,
        "h1_fvg_reached": ChecklistStatus.TRUE.value if h1_fvg_reached else ChecklistStatus.FALSE.value,
        "h4_fvg_reached": ChecklistStatus.TRUE.value if h4_fvg_reached else ChecklistStatus.FALSE.value,
        "first_mitigation": ChecklistStatus.UNKNOWN.value if is_first_mitigation is None else (ChecklistStatus.TRUE.value if is_first_mitigation else ChecklistStatus.FALSE.value),
        "asian_high_swept": sweep_flags["asian_high_swept"].value,
        "asian_low_swept": sweep_flags["asian_low_swept"].value,
        "london_high_swept": sweep_flags["london_high_swept"].value,
        "london_low_swept": sweep_flags["london_low_swept"].value,
        "pdh_swept": sweep_flags["pdh_swept"].value,
        "pdl_swept": sweep_flags["pdl_swept"].value,
        "crt_range": crt_summary,
        "directional_alignment": bias_summary["alignment"],
        "session": session_label,
        "ltf_m15_m5_m3_confirmation": ChecklistStatus.NOT_EVALUATED.value,
    }