import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = BASE_DIR / "config"


@dataclass
class AppSettings:
    data_provider: str
    broker_tz_mode: str
    broker_fixed_utc_offset: int
    display_timezone: str
    scan_interval_seconds: float
    stale_data_seconds: int
    news_enabled: bool
    db_path: str
    api_key: str
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_allowed_chat_ids: List[str]
    assets: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    sessions: Dict[str, Any] = field(default_factory=dict)
    alert_rules: Dict[str, Any] = field(default_factory=dict)

    def safe_public_dict(self) -> Dict[str, Any]:
        """Serialized settings for API responses — never exposes tokens or keys."""
        return {
            "data_provider": self.data_provider,
            "display_timezone": self.display_timezone,
            "scan_interval_seconds": self.scan_interval_seconds,
            "stale_data_seconds": self.stale_data_seconds,
            "news_enabled": self.news_enabled,
            "telegram_configured": bool(self.telegram_bot_token and self.telegram_chat_id),
            "assets": self.assets,
            "sessions": self.sessions,
            "alert_rules": self.alert_rules,
        }


def _load_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_settings() -> AppSettings:
    load_dotenv(BASE_DIR / ".env")
    allowed_raw = os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", os.getenv("TELEGRAM_CHAT_ID", ""))
    allowed = [c.strip() for c in allowed_raw.split(",") if c.strip()]

    assets_cfg = _load_yaml(CONFIG_DIR / "assets.yaml").get("assets", {})
    sessions_cfg = _load_yaml(CONFIG_DIR / "sessions.yaml")
    rules_cfg = _load_yaml(CONFIG_DIR / "alert_rules.yaml")

    raw_db = os.getenv("DB_PATH", "data_store/trading_tool.sqlite")
    db_path = raw_db if os.path.isabs(raw_db) else str(BASE_DIR / raw_db)

    return AppSettings(
        data_provider=os.getenv("DATA_PROVIDER", "mock").strip().lower(),
        broker_tz_mode=os.getenv("BROKER_TZ_MODE", "NY_PLUS_7").strip(),
        broker_fixed_utc_offset=int(os.getenv("BROKER_FIXED_UTC_OFFSET", "2")),
        display_timezone=os.getenv("DISPLAY_TIMEZONE", sessions_cfg.get("display_timezone", "Europe/Rome")),
        scan_interval_seconds=float(os.getenv("SCAN_INTERVAL_SECONDS", "1.0")),
        stale_data_seconds=int(os.getenv("STALE_DATA_SECONDS", "90")),
        news_enabled=os.getenv("NEWS_ENABLED", "false").lower() == "true",
        db_path=db_path,
        api_key=os.getenv("TRADING_TOOL_API_KEY", "change-me-local-dev-key"),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        telegram_allowed_chat_ids=allowed,
        assets=assets_cfg,
        sessions=sessions_cfg,
        alert_rules=rules_cfg,
    )

def apply_runtime_overrides(settings: AppSettings, overrides: Optional[Dict[str, Any]]) -> None:
    """Applies dashboard toggles saved in SQLite onto in-memory settings."""
    if not overrides or not isinstance(overrides, dict):
        return
    if overrides.get("display_timezone"):
        settings.display_timezone = str(overrides["display_timezone"])
        settings.sessions["display_timezone"] = settings.display_timezone
    if "off_session_notify" in overrides and overrides["off_session_notify"] is not None:
        settings.sessions["off_session_notify"] = bool(overrides["off_session_notify"])
    if "all_market_hours_monitoring" in overrides and overrides["all_market_hours_monitoring"] is not None:
        settings.sessions["all_market_hours_monitoring"] = bool(overrides["all_market_hours_monitoring"])
    for wkey, enabled in (overrides.get("session_windows") or {}).items():
        if wkey in settings.sessions.get("windows", {}):
            settings.sessions["windows"][wkey]["notify_enabled"] = bool(enabled)
    for asset, enabled in (overrides.get("enabled_assets") or {}).items():
        if asset in settings.assets:
            settings.assets[asset]["enabled"] = bool(enabled)
    if overrides.get("notifications"):
        settings.alert_rules.setdefault("notifications", {}).update(overrides["notifications"])
    if "sweep_categories" in overrides and overrides["sweep_categories"] is not None:
        settings.alert_rules.setdefault("liquidity_sweeps", {})["categories"] = list(overrides["sweep_categories"])