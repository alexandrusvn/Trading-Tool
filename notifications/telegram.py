import logging
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List

import requests

from core.models import AlertEvent, AlertEventType, ChecklistStatus

log = logging.getLogger("trading_tool.telegram")


class NotificationProvider(ABC):
    @abstractmethod
    def send_alert(self, event: AlertEvent, tv_symbol: str) -> bool: ...


def format_telegram_alert(event: AlertEvent) -> str:
    ck = event.checklist
    dec = 2 if event.current_price > 50 else 5

    def status_icon(val: str) -> str:
        if val == ChecklistStatus.TRUE.value:
            return "✅"
        if val == ChecklistStatus.FALSE.value:
            return "❌"
        if val == ChecklistStatus.NOT_EVALUATED.value:
            return "⏳"
        return "⚪"

    def dir_badge(val: str) -> str:
        v = (val or "UNKNOWN").upper()
        if v == "BULLISH":
            return "🟢 Bullish"
        if v == "BEARISH":
            return "🔴 Bearish"
        if v == "NEUTRAL":
            return "🟡 Neutral"
        return "⚪ Unknown"

    prio_badge = {
        "HIGH": "🔥 HIGH",
        "STANDARD": "⚡ STANDARD",
        "INFORMATIONAL": "ℹ️ INFO",
    }.get(event.priority.value, event.priority.value)

    zone_str = (
        f"{event.zone_low:.{dec}f} – {event.zone_high:.{dec}f}"
        if (event.zone_low is not None and event.zone_high is not None)
        else f"{event.current_price:.{dec}f}"
    )

    touch_note = (
        "🎯 First touch"
        if ck.get("first_mitigation") == ChecklistStatus.TRUE.value
        else f"📍 {event.touch_quality.replace('_', ' ').title()}"
    )
    if event.touch_quality == "JUMPED_ACROSS_UNCONFIRMED":
        touch_note = "⚠️ Price jumped across zone (touch unconfirmed)"

    if event.event_type == AlertEventType.LIQUIDITY_SWEEP and event.metadata:
        lvl_px = float(event.metadata.get("level_price", event.current_price))
        ext_px = float(event.metadata.get("sweep_extreme", event.current_price))
        rec_px = float(event.metadata.get("reclaim_close", event.current_price))
        rec_bars = event.metadata.get("reclaim_bars", 0)
        poi_block = (
            f"<b>💧 LIQUIDITY SWEEP &amp; RECLAIM</b>\n"
            f"• Event: <b>{event.zone_label}</b>\n"
            f"• Swept Level: <code>{lvl_px:.{dec}f}</code>  →  Extreme: <code>{ext_px:.{dec}f}</code>\n"
            f"• Reclaim Close: <code>{rec_px:.{dec}f}</code> ({rec_bars} M5 bars)\n"
            f"• Live Price: <code>{event.current_price:.{dec}f}</code>  (Spread: <code>{event.spread:.{dec}f}</code>)\n"
        )
    else:
        poi_block = (
            f"<b>🎯 POINT OF INTEREST</b>\n"
            f"• Type: <b>{event.zone_label}</b>\n"
            f"• Zone: <code>{zone_str}</code>\n"
            f"• Price: <code>{event.current_price:.{dec}f}</code>  (Spread: <code>{event.spread:.{dec}f}</code>)\n"
            f"• Status: {touch_note}\n"
        )

    h4_struct = ck.get("h4_structure", "UNKNOWN")
    h4_icon = "✅" if h4_struct in ("BULLISH", "BEARISH") else "⚪"

    return (
        f"<b>TRADING TOOL · {prio_badge} · {event.asset}</b> (<code>{event.broker_symbol}</code>)\n"
        f"<b>{event.event_type.value.replace('_', ' ').title()}</b>\n"
        f"🕒 {event.time_rome_str}  |  🏛 {event.session_name}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>📊 MARKET CONTEXT</b>\n"
        f"• Weekly (forming): {dir_badge(ck.get('weekly_candle_direction', 'UNKNOWN'))}\n"
        f"• Daily (forming): {dir_badge(ck.get('daily_candle_direction', 'UNKNOWN'))}\n"
        f"• H4 Structure: {dir_badge(h4_struct)}\n"
        f"• H1 Structure: {dir_badge(ck.get('h1_structure', 'UNKNOWN'))}\n"
        f"• Summary: <i>{event.overall_context}</i>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{poi_block}"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>📋 CHECKLIST</b>\n"
        f"{status_icon(ck.get('weekly_candle_above_open', 'UNKNOWN'))} Weekly candle above open\n"
        f"{status_icon(ck.get('daily_candle_above_open', 'UNKNOWN'))} Daily candle above open\n"
        f"{h4_icon} H4 structure: {dir_badge(h4_struct)}\n"
        f"{status_icon(ck.get('h1_fvg_reached', 'FALSE'))} H1 FVG reached\n"
        f"{status_icon(ck.get('h4_fvg_reached', 'FALSE'))} H4 FVG reached\n"
        f"{status_icon(ck.get('asian_low_swept', 'UNKNOWN'))} Asian Low swept  ·  {status_icon(ck.get('asian_high_swept', 'UNKNOWN'))} Asian High swept\n"
        f"{status_icon(ck.get('london_low_swept', 'UNKNOWN'))} London Low swept  ·  {status_icon(ck.get('london_high_swept', 'UNKNOWN'))} London High swept\n"
        f"{status_icon(ck.get('ltf_m15_m5_m3_confirmation', 'NOT_EVALUATED'))} M15 / M5 / M3 confirmation (manual)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Review M15, M5, and M3 before making any discretionary decision.</i>"
    )


class TelegramNotificationProvider(NotificationProvider):
    def __init__(self, bot_token: str, chat_id: str, allowed_chat_ids: List[str]) -> None:
        self._token = bot_token
        self._chat_id = chat_id
        self._allowed = set(allowed_chat_ids) | ({chat_id} if chat_id else set())
        self._offset = 0
        self._stop = threading.Event()

    def is_configured(self) -> bool:
        return bool(self._token and self._chat_id)

    def send_alert(self, event: AlertEvent, tv_symbol: str) -> bool:
        text = format_telegram_alert(event)
        if not self.is_configured():
            log.info("[TELEGRAM DRY-RUN] %s | %s | %s", event.asset, event.zone_label, event.priority.value)
            return True

        keyboard = {
            "inline_keyboard": [
                [{"text": "📈 Open Chart", "url": f"https://www.tradingview.com/chart/?symbol={tv_symbol}"}],
                [
                    {"text": "✅ Acknowledge", "callback_data": f"ack:{event.alert_id}"},
                    {"text": "⏰ Snooze 30m", "callback_data": f"snooze:{event.alert_id}"},
                ],
                [
                    {"text": "👁 Watch Level", "callback_data": f"watch:{event.zone_id or ''}"},
                    {"text": f"🔇 Mute {event.asset}", "callback_data": f"mute:{event.asset}"},
                ],
            ]
        }
        return self._post_retry(
            f"https://api.telegram.org/bot{self._token}/sendMessage",
            {"chat_id": self._chat_id, "text": text, "parse_mode": "HTML", "reply_markup": keyboard},
        )

    def _post_retry(self, url: str, payload: Dict[str, Any]) -> bool:
        for attempt in range(1, 4):
            try:
                resp = requests.post(url, json=payload, timeout=10)
                if resp.status_code == 200:
                    return True
                if resp.status_code == 429:
                    wait = float(resp.json().get("parameters", {}).get("retry_after", 3))
                    time.sleep(min(wait, 25.0))
                else:
                    log.error("Telegram HTTP %d on attempt %d", resp.status_code, attempt)
                    time.sleep(2 * attempt)
            except requests.RequestException as exc:
                log.error("Telegram network error (%s) on attempt %d", type(exc).__name__, attempt)
                time.sleep(2 * attempt)
        return False

    def handle_authorized_callback(
        self, sender_chat_id: str, callback_data: str, on_action: Callable[[str, str], str]
    ) -> str:
        if str(sender_chat_id) not in self._allowed:
            log.warning("Unauthorized Telegram callback blocked from chat_id=%s", sender_chat_id)
            return "UNAUTHORIZED"
        action, _, target = callback_data.partition(":")
        return on_action(action, target)

    def start_callback_poller(self, on_action: Callable[[str, str], str]) -> None:
        if not self.is_configured():
            return

        def _loop() -> None:
            url = f"https://api.telegram.org/bot{self._token}/getUpdates"
            while not self._stop.is_set():
                try:
                    r = requests.get(url, params={"offset": self._offset, "timeout": 15}, timeout=20)
                    if r.status_code == 200:
                        for upd in r.json().get("result", []):
                            self._offset = upd["update_id"] + 1
                            cb = upd.get("callback_query")
                            if cb:
                                cid = str(cb.get("message", {}).get("chat", {}).get("id", ""))
                                reply = self.handle_authorized_callback(cid, cb.get("data", ""), on_action)
                                requests.post(
                                    f"https://api.telegram.org/bot{self._token}/answerCallbackQuery",
                                    json={"callback_query_id": cb["id"], "text": reply[:180]},
                                    timeout=5,
                                )
                except Exception:
                    time.sleep(5)

        threading.Thread(target=_loop, daemon=True).start()

    def stop(self) -> None:
        self._stop.set()