import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import List

from analysis.candle_context import compute_candle_context
from analysis.fair_value_gaps import detect_and_update_fvgs
from analysis.levels_and_checklist import detect_liquidity_sweep_reclaims
from analysis.market_structure import analyze_timeframe_structure, summarize_directional_context
from config.settings import apply_runtime_overrides, load_settings
from core.clock import evaluate_session_state, is_fx_cfd_market_open
from core.models import (
    AlertEvent,
    AlertEventType,
    Candle,
    ChecklistStatus,
    MarketLevel,
    StructureBias,
    StructureSnapshot,
    ZoneState,
)
from data.mock_provider import MockMarketDataProvider
from monitoring.engine import MarketScanner, detect_zone_touch
from notifications.telegram import NotificationProvider, TelegramNotificationProvider, format_telegram_alert
from storage.database import TradingToolDB


class RecordingNotifier(NotificationProvider):
    def __init__(self) -> None:
        self.sent: List[AlertEvent] = []

    def send_alert(self, event: AlertEvent, tv_symbol: str) -> bool:
        self.sent.append(event)
        return True


def _make_fvg_candles(base_utc: datetime, step_sec: int, direction: str, low_edge: float, high_edge: float) -> List[Candle]:
    out: List[Candle] = []
    p = low_edge - 0.0004 if direction == "BULLISH" else high_edge + 0.0004
    for k in range(12):
        t0 = base_utc - timedelta(seconds=step_sec * (16 - k))
        out.append(Candle(t0, t0 + timedelta(seconds=step_sec), p, p + 0.0004, p - 0.0004, p, is_closed=True))
    t_a = base_utc - timedelta(seconds=step_sec * 4)
    t_b = base_utc - timedelta(seconds=step_sec * 3)
    t_c = base_utc - timedelta(seconds=step_sec * 2)
    t_f = base_utc - timedelta(seconds=step_sec)
    if direction == "BULLISH":
        out.append(Candle(t_a, t_b, low_edge - 0.0005, low_edge, low_edge - 0.0006, low_edge - 0.0001, is_closed=True))
        out.append(Candle(t_b, t_c, low_edge - 0.0001, high_edge + 0.0006, low_edge - 0.0002, high_edge + 0.0005, is_closed=True))
        out.append(Candle(t_c, t_f, high_edge + 0.0005, high_edge + 0.0012, high_edge, high_edge + 0.0010, is_closed=True))
        out.append(Candle(t_f, base_utc, high_edge + 0.0010, high_edge + 0.0012, high_edge + 0.0004, high_edge + 0.0009, is_closed=False))
    else:
        out.append(Candle(t_a, t_b, high_edge + 0.0005, high_edge + 0.0006, high_edge, high_edge + 0.0001, is_closed=True))
        out.append(Candle(t_b, t_c, high_edge + 0.0001, high_edge + 0.0002, low_edge - 0.0006, low_edge - 0.0005, is_closed=True))
        out.append(Candle(t_c, t_f, low_edge - 0.0005, low_edge, low_edge - 0.0012, low_edge - 0.0010, is_closed=True))
        out.append(Candle(t_f, base_utc, low_edge - 0.0010, low_edge - 0.0004, low_edge - 0.0012, low_edge - 0.0009, is_closed=False))
    return out


def test_italy_ny_dst_mismatch_and_market_closure():
    settings = load_settings()
    mar_gap = datetime(2026, 3, 16, 6, 30, tzinfo=timezone.utc)
    st = evaluate_session_state(mar_gap, settings.sessions)
    assert st["market_open"] is True and st["notify_eligible"] is True
    assert "07:30:00 Europe/Rome (CET)" in st["rome"] and "02:30 EDT" in st["ny"]

    st2 = evaluate_session_state(datetime(2026, 3, 30, 6, 30, tzinfo=timezone.utc), settings.sessions)
    assert "08:30:00 Europe/Rome (CEST)" in st2["rome"]

    is_open, reason = is_fx_cfd_market_open(datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc))
    assert is_open is False and reason == "WEEKEND_CLOSED"


def test_candle_context_zero_range_and_missing_data():
    ctx_missing = compute_candle_context("D1", [], 1.1000)
    assert ctx_missing.data_available is False and ctx_missing.zone_position == "UNKNOWN"

    t = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    ctx_zero = compute_candle_context("D1", [Candle(t, t + timedelta(hours=24), 1.1, 1.1, 1.1, 1.1, is_closed=False)], 1.1)
    assert ctx_zero.range_position_pct is None and ctx_zero.zone_position == "EQUILIBRIUM"


def test_conflicting_timeframe_structure_reported_honestly():
    assert analyze_timeframe_structure("H4", [], 3, 3)[0].bias == StructureBias.INSUFFICIENT_DATA
    bull = StructureSnapshot("H4", StructureBias.BULLISH, "BOS_BULL", "HH+HL", 1.10, 1.08, "ok")
    bear = StructureSnapshot("H1", StructureBias.BEARISH, "BOS_BEAR", "LH+LL", 1.095, 1.085, "ok")
    res = summarize_directional_context(bull, bull, bull, bear, "BULLISH", "BULLISH")
    assert res["alignment"] == "CONFLICTING_PULLBACK" and "retracement" in res["summary"].lower()


def test_fvg_detection_mitigation_and_close_invalidation():
    t_now = datetime(2026, 12, 9, 14, 30, tzinfo=timezone.utc)
    bars = _make_fvg_candles(t_now, 3600, "BULLISH", 1.08420, 1.08510)
    fvgs = detect_and_update_fvgs("EURUSD", "H1", bars, 1.08580, {}, min_atr_ratio=0.10, now_utc=t_now)
    assert len(fvgs) == 1 and fvgs[0].state in (ZoneState.ACTIVE_UNTOUCHED, ZoneState.APPROACHING)
    target_id = fvgs[0].zone_id

    bars[-1].is_closed = True
    bars.append(Candle(t_now, t_now + timedelta(hours=1), 1.08450, 1.08460, 1.08350, 1.08380, is_closed=True))
    fvgs2 = detect_and_update_fvgs("EURUSD", "H1", bars, 1.08380, {}, min_atr_ratio=0.10, now_utc=t_now + timedelta(hours=1))
    orig_zone = next(z for z in fvgs2 if z.zone_id == target_id)
    assert orig_zone.state == ZoneState.INVALIDATED


def test_touch_dedup_overlap_no_ltf_required_and_restart_recovery():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "tt.sqlite")
        settings = load_settings()
        settings.db_path = db_path
        for k in settings.assets:
            settings.assets[k]["enabled"] = (k == "EURUSD")

        t_now = datetime(2026, 12, 9, 14, 30, tzinfo=timezone.utc)
        mock = MockMarketDataProvider(ref_utc=t_now)
        mock.set_candles("EURUSD", "H1", _make_fvg_candles(t_now, 3600, "BULLISH", 1.08420, 1.08510))
        mock.set_candles("EURUSD", "H4", _make_fvg_candles(t_now, 14400, "BULLISH", 1.08400, 1.08520))
        mock.set_tick("EURUSD", 1.08600, t_now)

        db = TradingToolDB(db_path)
        try:
            notifier = RecordingNotifier()
            scanner = MarketScanner(settings, mock, db, notifier)

            assert scanner.scan_once(now_utc=t_now, warmup_only=True) == []

            t1 = t_now + timedelta(seconds=5)
            mock.set_tick("EURUSD", 1.08480, t1)
            alerts = scanner.scan_once(now_utc=t1)
            assert len(alerts) == 1
            assert alerts[0].priority.value == "HIGH"
            assert alerts[0].checklist["h1_fvg_reached"] == ChecklistStatus.TRUE.value
            assert alerts[0].checklist["h4_fvg_reached"] == ChecklistStatus.TRUE.value
            assert alerts[0].checklist["ltf_m15_m5_m3_confirmation"] == ChecklistStatus.NOT_EVALUATED.value
            assert "TRADING TOOL" in format_telegram_alert(alerts[0])

            t2 = t1 + timedelta(seconds=5)
            mock.set_tick("EURUSD", 1.08460, t2)
            assert scanner.scan_once(now_utc=t2) == []

            t3 = t2 + timedelta(seconds=5)
            mock.set_tick("EURUSD", 1.08580, t3)
            scanner.scan_once(now_utc=t3)
            t4 = t3 + timedelta(seconds=5)
            mock.set_tick("EURUSD", 1.08470, t4)
            assert scanner.scan_once(now_utc=t4) == []

            scanner2 = MarketScanner(settings, mock, db, notifier)
            scanner2.scan_once(now_utc=t4 + timedelta(seconds=2), warmup_only=True)
            assert scanner2.scan_once(now_utc=t4 + timedelta(seconds=5)) == []

            mock.set_tick("EURUSD", 1.08450, t_now - timedelta(minutes=10))
            scanner2.scan_once(now_utc=t4 + timedelta(seconds=10))
            assert scanner2.data_stale is True

            hit, quality = detect_zone_touch(1.0860, 1.0830, 1.0842, 1.0851)
            assert hit is True and quality == "JUMPED_ACROSS_UNCONFIRMED"

            tg = TelegramNotificationProvider("dummy", "12345", ["12345"])
            assert tg.handle_authorized_callback("99999", "ack:AL_1", lambda a, t: "OK") == "UNAUTHORIZED"
            assert tg.handle_authorized_callback("12345", "ack:AL_1", lambda a, t: "OK") == "OK"
        finally:
            db.close()


def test_liquidity_sweep_reclaim_detection_and_breakout_rejection():
    t_now = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    level = MarketLevel("EU_ASIA_L", "EURUSD", "ASIAN_LOW", "Asian Session Low", 1.08400, timeframe="M15")

    bars: List[Candle] = []
    for k in range(10):
        t0 = t_now - timedelta(minutes=5 * (12 - k))
        bars.append(Candle(t0, t0 + timedelta(minutes=5), 1.0850, 1.0854, 1.0846, 1.0851, is_closed=True))
    t_sw = t_now - timedelta(minutes=10)
    bars.append(Candle(t_sw, t_sw + timedelta(minutes=5), 1.0848, 1.0849, 1.08350, 1.08380, is_closed=True))
    t_rc = t_now - timedelta(minutes=5)
    bars.append(Candle(t_rc, t_now, 1.08380, 1.08460, 1.08370, 1.08445, is_closed=True))

    sweeps = detect_liquidity_sweep_reclaims("EURUSD", [level], bars, t_now)
    assert len(sweeps) == 1
    assert sweeps[0].direction == "BULLISH"
    assert sweeps[0].reclaimed is True
    assert sweeps[0].reclaim_bars == 1
    assert sweeps[0].sweep_extreme == 1.08350

    bars_breakout = bars[:-1] + [Candle(t_rc, t_now, 1.08380, 1.08395, 1.08320, 1.08340, is_closed=True)]
    assert detect_liquidity_sweep_reclaims("EURUSD", [level], bars_breakout, t_now) == []


def test_scanner_emits_and_deduplicates_sweep_alerts_across_restarts():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = os.path.join(tmp, "tt_sweep.sqlite")
        settings = load_settings()
        settings.db_path = db_path
        for k in settings.assets:
            settings.assets[k]["enabled"] = (k == "EURUSD")

        t0 = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
        mock = MockMarketDataProvider(ref_utc=t0)

        d1_prev = Candle(t0 - timedelta(days=2), t0 - timedelta(days=1), 1.0850, 1.09000, 1.08200, 1.0860, is_closed=True)
        d1_curr = Candle(t0 - timedelta(hours=8), t0 + timedelta(hours=16), 1.0860, 1.09050, 1.0855, 1.0895, is_closed=False)
        mock.set_candles("EURUSD", "D1", [d1_prev, d1_curr])

        m5_base: List[Candle] = []
        for k in range(12):
            bt = t0 - timedelta(minutes=5 * (13 - k))
            m5_base.append(Candle(bt, bt + timedelta(minutes=5), 1.0890, 1.0894, 1.0886, 1.0891, is_closed=True))
        mock.set_candles("EURUSD", "M5", m5_base)
        mock.set_tick("EURUSD", 1.08920, t0)

        db = TradingToolDB(db_path)
        try:
            notifier = RecordingNotifier()
            scanner = MarketScanner(settings, mock, db, notifier)
            assert scanner.scan_once(now_utc=t0, warmup_only=True) == []

            t1 = t0 + timedelta(minutes=5)
            m5_swept = m5_base + [Candle(t0, t1, 1.0891, 1.09060, 1.0890, 1.08970, is_closed=True)]
            mock.set_candles("EURUSD", "M5", m5_swept)
            mock.set_tick("EURUSD", 1.08970, t1)

            alerts = scanner.scan_once(now_utc=t1)
            sweep_alerts = [a for a in alerts if a.event_type == AlertEventType.LIQUIDITY_SWEEP]
            assert len(sweep_alerts) == 1
            assert sweep_alerts[0].priority.value == "HIGH"
            assert sweep_alerts[0].checklist["pdh_swept"] == ChecklistStatus.TRUE.value
            assert sweep_alerts[0].checklist["ltf_m15_m5_m3_confirmation"] == ChecklistStatus.NOT_EVALUATED.value

            assert [a for a in scanner.scan_once(now_utc=t1 + timedelta(seconds=5)) if a.event_type == AlertEventType.LIQUIDITY_SWEEP] == []
            scanner2 = MarketScanner(settings, mock, db, notifier)
            scanner2.scan_once(now_utc=t1 + timedelta(seconds=10), warmup_only=True)
            assert [a for a in scanner2.scan_once(now_utc=t1 + timedelta(seconds=15)) if a.event_type == AlertEventType.LIQUIDITY_SWEEP] == []
        finally:
            db.close()

def test_customizable_asia_and_off_session_toggles():
    settings = load_settings()
    # Mon 05:30 NY (11:30 CET) = Off-Session gap between London KZ and NY Morning
    off_sess_utc = datetime(2026, 12, 14, 10, 30, tzinfo=timezone.utc)
    # Mon 21:00 NY (03:00 CET) = Asian Session
    asia_utc = datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc)

    # Defaults: both Off-Session and Asia are OFF
    assert evaluate_session_state(off_sess_utc, settings.sessions)["notify_eligible"] is False
    assert evaluate_session_state(asia_utc, settings.sessions)["notify_eligible"] is False

    # Enable Off-Session only -> Off-Session fires, Asia stays OFF
    apply_runtime_overrides(settings, {"off_session_notify": True})
    assert evaluate_session_state(off_sess_utc, settings.sessions)["notify_eligible"] is True
    assert evaluate_session_state(asia_utc, settings.sessions)["notify_eligible"] is False

    # Enable Asian Session -> Asia fires too
    apply_runtime_overrides(settings, {"session_windows": {"ASIAN_RANGE": True}})
    assert evaluate_session_state(asia_utc, settings.sessions)["notify_eligible"] is True