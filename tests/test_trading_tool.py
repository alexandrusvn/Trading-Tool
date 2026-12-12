import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import List

from analysis.candle_context import compute_candle_context
from analysis.fair_value_gaps import detect_and_update_fvgs
from analysis.market_structure import analyze_timeframe_structure, summarize_directional_context
from config.settings import load_settings
from core.clock import evaluate_session_state, is_fx_cfd_market_open
from core.models import AlertEvent, Candle, ChecklistStatus, StructureBias, StructureSnapshot, ZoneState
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
    # Keep warmup bars continuous with candle t_a so no accidental pre-gaps form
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
    mar_gap = datetime(2026, 3, 16, 6, 30, tzinfo=timezone.utc)  # 02:30 EDT = 07:30 CET (5h diff)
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
        notifier = RecordingNotifier()
        scanner = MarketScanner(settings, mock, db, notifier)

        # Warmup above zone
        assert scanner.scan_once(now_utc=t_now, warmup_only=True) == []

        # Live tick hits overlapping H1+H4 FVG -> 1 HIGH alert, no LTF confirmation required
        t1 = t_now + timedelta(seconds=5)
        mock.set_tick("EURUSD", 1.08480, t1)
        alerts = scanner.scan_once(now_utc=t1)
        assert len(alerts) == 1
        assert alerts[0].priority.value == "HIGH"
        assert alerts[0].checklist["h1_fvg_reached"] == ChecklistStatus.TRUE.value
        assert alerts[0].checklist["h4_fvg_reached"] == ChecklistStatus.TRUE.value
        assert alerts[0].checklist["ltf_m15_m5_m3_confirmation"] == ChecklistStatus.NOT_EVALUATED.value
        assert "TRADING TOOL" in format_telegram_alert(alerts[0])

        # Staying inside zone -> no duplicate
        t2 = t1 + timedelta(seconds=5)
        mock.set_tick("EURUSD", 1.08460, t2)
        assert scanner.scan_once(now_utc=t2) == []

        # Leave and re-enter -> no duplicate (reentry_alerts=false)
        t3 = t2 + timedelta(seconds=5)
        mock.set_tick("EURUSD", 1.08580, t3)
        scanner.scan_once(now_utc=t3)
        t4 = t3 + timedelta(seconds=5)
        mock.set_tick("EURUSD", 1.08470, t4)
        assert scanner.scan_once(now_utc=t4) == []

        # Restart recovery loads persisted zone state -> still no duplicate
        scanner2 = MarketScanner(settings, mock, db, notifier)
        scanner2.scan_once(now_utc=t4 + timedelta(seconds=2), warmup_only=True)
        assert scanner2.scan_once(now_utc=t4 + timedelta(seconds=5)) == []

        # Stale data check halts alerts
        mock.set_tick("EURUSD", 1.08450, t_now - timedelta(minutes=10))
        scanner2.scan_once(now_utc=t4 + timedelta(seconds=10))
        assert scanner2.data_stale is True

        # Price jump detection & Telegram callback auth
        hit, quality = detect_zone_touch(1.0860, 1.0830, 1.0842, 1.0851)
        assert hit is True and quality == "JUMPED_ACROSS_UNCONFIRMED"

        tg = TelegramNotificationProvider("dummy", "12345", ["12345"])
        assert tg.handle_authorized_callback("99999", "ack:AL_1", lambda a, t: "OK") == "UNAUTHORIZED"
        assert tg.handle_authorized_callback("12345", "ack:AL_1", lambda a, t: "OK") == "OK"
        db.close()