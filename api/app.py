import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from config.settings import AppSettings, BASE_DIR
from core.clock import evaluate_session_state, format_short_rome
from core.models import AlertEvent, AlertEventType, AlertPriority
from monitoring.engine import MarketScanner
from news.provider import DisabledNewsProvider
from storage.database import TradingToolDB
from config.settings import AppSettings, BASE_DIR, apply_runtime_overrides


class CustomLevelIn(BaseModel):
    asset: str
    label: str
    price: float
    upper: Optional[float] = None
    lower: Optional[float] = None


class SettingsUpdateIn(BaseModel):
    display_timezone: Optional[str] = None
    off_session_notify: Optional[bool] = None
    all_market_hours_monitoring: Optional[bool] = None
    session_windows: Optional[Dict[str, bool]] = None
    enabled_assets: Optional[Dict[str, bool]] = None
    notifications: Optional[Dict[str, Any]] = None
    sweep_categories: Optional[List[str]] = None


class JournalEntryIn(BaseModel):
    alert_id: Optional[str] = None
    asset: str
    checklist: Dict[str, bool]
    decision: str
    notes: str = ""
    outcome_r: Optional[float] = None


class ConnectionManager:
    def __init__(self) -> None:
        self.clients: List[WebSocket] = []

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.clients:
            self.clients.remove(ws)


def create_app(settings: AppSettings, db: TradingToolDB, scanner: MarketScanner) -> FastAPI:
    app = FastAPI(title="Trading Tool V1.0 — HTF Market Notifier", version="1.0.0")
    ws_mgr = ConnectionManager()
    news_provider = DisabledNewsProvider()
    apply_runtime_overrides(settings, db.get_kv("runtime_settings_overrides", {}))

    def require_auth(x_api_key: Optional[str] = Header(default=None)) -> None:
        if settings.api_key and settings.api_key != "change-me-local-dev-key":
            if x_api_key != settings.api_key:
                raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

    @app.get("/")
    def root_redirect():
        return RedirectResponse(url="/trading-tool")

    @app.get("/trading-tool", response_class=HTMLResponse)
    def serve_dashboard() -> HTMLResponse:
        return HTMLResponse((BASE_DIR / "web" / "trading_tool.html").read_text(encoding="utf-8"))

    @app.get("/api/trading-tool/status")
    def get_status() -> Dict[str, Any]:
        sess = evaluate_session_state(datetime.now(timezone.utc), settings.sessions)
        return {
            "product": "Trading Tool V1.0",
            "mode": "Market Watch (Read-Only Alert Assistant)",
            "data_provider": settings.data_provider,
            "connected": scanner.connected,
            "data_stale": scanner.data_stale,
            "paused": scanner.is_paused(),
            "heartbeat_utc": db.get_kv("scanner_heartbeat_utc"),
            "news_enabled": news_provider.is_enabled(),
            "session": sess,
            "metrics": db.get_alert_metrics(),
        }

    @app.get("/api/trading-tool/assets")
    def get_assets() -> Dict[str, Any]:
        return {"assets": list(scanner.latest_snapshots.values())}

    @app.get("/api/trading-tool/context/{symbol}")
    def get_context(symbol: str) -> Dict[str, Any]:
        snap = scanner.latest_snapshots.get(symbol.upper())
        if not snap:
            raise HTTPException(status_code=404, detail=f"Asset {symbol} not loaded")
        return snap

    @app.get("/api/trading-tool/levels/{symbol}")
    def get_levels(symbol: str) -> Dict[str, Any]:
        snap = scanner.latest_snapshots.get(symbol.upper())
        if not snap:
            raise HTTPException(status_code=404, detail=f"Asset {symbol} not loaded")
        return {"asset": symbol.upper(), "fvgs": snap["fvgs"], "levels": snap["levels"]}

    @app.get("/api/trading-tool/candles/{symbol}/{timeframe}")
    def get_candles(symbol: str, timeframe: str, count: int = 120) -> Dict[str, Any]:
        tf = timeframe.upper()
        if tf not in ("W1", "D1", "H4", "H1", "M15", "M5", "M3"):
            raise HTTPException(status_code=400, detail="Unsupported timeframe")
        bars = scanner.provider.get_candles(symbol.upper(), tf, count)
        return {
            "asset": symbol.upper(),
            "timeframe": tf,
            "candles": [{"time": int(c.time_utc.timestamp()), "open": c.open, "high": c.high, "low": c.low, "close": c.close} for c in bars],
        }

    @app.get("/api/trading-tool/alerts")
    def get_alerts(limit: int = 60, include_suppressed: bool = False) -> Dict[str, Any]:
        return {"alerts": db.list_alerts(limit=limit, include_suppressed=include_suppressed)}

    @app.get("/api/trading-tool/settings")
    def get_settings() -> Dict[str, Any]:
        apply_runtime_overrides(settings, db.get_kv("runtime_settings_overrides", {}))
        return settings.safe_public_dict()

    @app.post("/api/trading-tool/settings", dependencies=[Depends(require_auth)])
    def update_settings(body: SettingsUpdateIn) -> Dict[str, Any]:
        overrides = db.get_kv("runtime_settings_overrides", {})
        if not isinstance(overrides, dict):
            overrides = {}

        if body.display_timezone:
            overrides["display_timezone"] = body.display_timezone
        if body.off_session_notify is not None:
            overrides["off_session_notify"] = bool(body.off_session_notify)
        if body.all_market_hours_monitoring is not None:
            overrides["all_market_hours_monitoring"] = bool(body.all_market_hours_monitoring)
        if body.session_windows:
            overrides.setdefault("session_windows", {}).update(
                {k: bool(v) for k, v in body.session_windows.items()}
            )
        if body.enabled_assets:
            overrides.setdefault("enabled_assets", {}).update(
                {k: bool(v) for k, v in body.enabled_assets.items()}
            )
        if body.notifications:
            overrides.setdefault("notifications", {}).update(body.notifications)
        if body.sweep_categories is not None:
            overrides["sweep_categories"] = list(body.sweep_categories)

        db.set_kv("runtime_settings_overrides", overrides)
        apply_runtime_overrides(settings, overrides)
        return {"ok": True, "settings": settings.safe_public_dict()}

    @app.post("/api/trading-tool/levels", dependencies=[Depends(require_auth)])
    def add_custom_level(body: CustomLevelIn) -> Dict[str, Any]:
        lid = f"CUST_{body.asset.upper()}_{hashlib.sha1(f'{body.label}|{body.price}'.encode()).hexdigest()[:8].upper()}"
        db.add_custom_level(lid, body.asset.upper(), body.label, body.price, body.upper, body.lower)
        return {"ok": True, "level_id": lid}

    @app.post("/api/trading-tool/alerts/test", dependencies=[Depends(require_auth)])
    def send_test_alert() -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        snap = scanner.latest_snapshots.get("EURUSD")
        px = snap["price"] if snap else 1.08495
        sp = snap["spread"] if snap else 0.00008
        w1_dir = snap["weekly_dir"] if snap else "BULLISH"
        d1_dir = snap["daily_dir"] if snap else "BULLISH"
        h4_st = snap["h4_structure"] if snap else "BULLISH"
        h1_st = snap["h1_structure"] if snap else "BEARISH"
        ctx_txt = snap["overall_context"] if snap else "Bullish H4 with H1 bearish retracement"

        ev = AlertEvent(
            f"TEST_{int(now.timestamp())}", "EURUSD", snap["broker_symbol"] if snap else "EURUSD",
            AlertEventType.LEVEL_REACHED, AlertPriority.HIGH, "H1",
            "Test Notification — Trading Tool V1.0", None, "H1 Bullish FVG (Test)",
            round(px - 0.00070, 5), round(px + 0.00020, 5), px, px, round(px + sp, 5), sp,
            "EXACT_TOUCH", "Test Preview", now, format_short_rome(now, settings.display_timezone),
            ctx_txt,
            {
                "weekly_candle_direction": w1_dir,
                "daily_candle_direction": d1_dir,
                "weekly_candle_above_open": "TRUE" if w1_dir == "BULLISH" else "FALSE",
                "daily_candle_above_open": "TRUE" if d1_dir == "BULLISH" else "FALSE",
                "h4_structure": h4_st,
                "h1_structure": h1_st,
                "h1_fvg_reached": "TRUE",
                "h4_fvg_reached": "FALSE",
                "first_mitigation": "TRUE",
                "asian_low_swept": "TRUE",
                "asian_high_swept": "FALSE",
                "london_low_swept": "FALSE",
                "london_high_swept": "FALSE",
                "ltf_m15_m5_m3_confirmation": "NOT_EVALUATED",
            },
        )
        ok = scanner.notifier.send_alert(ev, "OANDA:EURUSD")
        return {"ok": ok, "alert_id": ev.alert_id}

    @app.post("/api/trading-tool/alerts/{alert_id}/acknowledge", dependencies=[Depends(require_auth)])
    def ack_alert(alert_id: str) -> Dict[str, Any]:
        db.acknowledge_alert(alert_id)
        return {"ok": True, "alert_id": alert_id}

    @app.post("/api/trading-tool/alerts/{alert_id}/snooze", dependencies=[Depends(require_auth)])
    def snooze_alert(alert_id: str, minutes: int = 30) -> Dict[str, Any]:
        until = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
        db.snooze_alert(alert_id, until)
        return {"ok": True, "snoozed_until_utc": until}

    @app.post("/api/trading-tool/monitoring/pause", dependencies=[Depends(require_auth)])
    def pause_monitoring() -> Dict[str, Any]:
        db.set_kv("monitoring_paused", True)
        return {"ok": True, "paused": True}

    @app.post("/api/trading-tool/monitoring/resume", dependencies=[Depends(require_auth)])
    def resume_monitoring() -> Dict[str, Any]:
        db.set_kv("monitoring_paused", False)
        return {"ok": True, "paused": False}

    @app.get("/api/trading-tool/journal")
    def get_journal() -> Dict[str, Any]:
        return {"entries": db.list_journal()}

    @app.post("/api/trading-tool/journal", dependencies=[Depends(require_auth)])
    def post_journal(body: JournalEntryIn) -> Dict[str, Any]:
        eid = db.add_journal_entry(body.alert_id, body.asset.upper(), body.checklist, body.decision, body.notes, body.outcome_r)
        return {"ok": True, "entry_id": eid}

    @app.websocket("/ws/trading-tool")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws_mgr.connect(ws)
        try:
            while True:
                await ws.send_json({
                    "type": "heartbeat",
                    "session": evaluate_session_state(datetime.now(timezone.utc), settings.sessions),
                    "data_stale": scanner.data_stale,
                    "assets": list(scanner.latest_snapshots.values()),
                })
                await asyncio.sleep(2.0)
        except WebSocketDisconnect:
            ws_mgr.disconnect(ws)

    return app