import argparse
import logging
import threading
from datetime import datetime, timedelta, timezone

import uvicorn

from api.app import create_app
from config.settings import BASE_DIR, load_settings
from data.mock_provider import MockMarketDataProvider
from monitoring.engine import MarketScanner, SingleInstanceLock
from notifications.telegram import TelegramNotificationProvider
from storage.database import TradingToolDB


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )


def build_runtime(provider_override: str = None):
    settings = load_settings()
    if provider_override:
        settings.data_provider = provider_override

    db = TradingToolDB(settings.db_path)
    if settings.data_provider == "mt5":
        from data.mt5_provider import MT5MarketDataProvider
        provider = MT5MarketDataProvider(settings.broker_tz_mode, settings.broker_fixed_utc_offset)
    else:
        provider = MockMarketDataProvider()

    notifier = TelegramNotificationProvider(
        settings.telegram_bot_token,
        settings.telegram_chat_id,
        settings.telegram_allowed_chat_ids,
    )
    scanner = MarketScanner(settings, provider, db, notifier)
    return settings, db, provider, notifier, scanner


def main() -> None:
    parser = argparse.ArgumentParser(description="Trading Tool V1.0 — HTF Market Notifier")
    parser.add_argument("--mode", choices=["all", "scanner", "api"], default="all")
    parser.add_argument("--provider", choices=["mock", "mt5"], default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    setup_logging()
    log = logging.getLogger("trading_tool.main")
    settings, db, provider, notifier, scanner = build_runtime(args.provider)

    lock = SingleInstanceLock(str(BASE_DIR / "data_store" / "scanner.lock"))
    stop_event = threading.Event()

    def _handle_tg_callback(action: str, target: str) -> str:
        if action == "ack":
            db.acknowledge_alert(target)
            return "Alert acknowledged."
        if action == "snooze":
            until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
            db.snooze_alert(target, until)
            return "Snoozed for 30 minutes."
        if action == "watch" and target:
            db.set_zone_watched(target, True)
            return f"Watching zone {target}."
        if action == "mute" and target:
            muted = set(db.get_kv("muted_assets", []) or [])
            muted.add(target)
            db.set_kv("muted_assets", sorted(muted))
            return f"Muted {target}."
        return "Unknown action."

    def _scanner_loop() -> None:
        if not lock.acquire():
            log.error("Another scanner instance is already running! Aborting duplicate worker.")
            return
        try:
            provider.connect()
            notifier.start_callback_poller(_handle_tg_callback)
            log.info("Running startup warmup (historical touches suppressed)...")
            scanner.scan_once(warmup_only=True)
            log.info("Scanner live | Provider=%s | Interval=%.1fs", settings.data_provider, settings.scan_interval_seconds)
            while not stop_event.is_set():
                try:
                    scanner.scan_once()
                except Exception as exc:
                    log.exception("Scanner cycle error: %s", exc)
                stop_event.wait(settings.scan_interval_seconds)
        finally:
            notifier.stop()
            provider.disconnect()
            lock.release()

    if args.mode == "scanner":
        try:
            _scanner_loop()
        except KeyboardInterrupt:
            stop_event.set()
        finally:
            db.close()
        return

    if args.mode == "all":
        threading.Thread(target=_scanner_loop, daemon=True).start()
    else:
        provider.connect()
        scanner.scan_once(warmup_only=True)

    app = create_app(settings, db, scanner)
    log.info("Trading Tool Dashboard: http://%s:%d/trading-tool", args.host, args.port)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        stop_event.set()
        db.close()


if __name__ == "__main__":
    main()