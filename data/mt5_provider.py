import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import MetaTrader5 as mt5

from core.clock import NY_TZ, UTC_TZ
from core.models import Candle, MarketTick
from data.provider import MarketDataProvider, TF_SECONDS

log = logging.getLogger("trading_tool.mt5")

MT5_TF_MAP = {
    "W1": mt5.TIMEFRAME_W1,
    "D1": mt5.TIMEFRAME_D1,
    "H4": mt5.TIMEFRAME_H4,
    "H1": mt5.TIMEFRAME_H1,
    "M15": mt5.TIMEFRAME_M15,
    "M5": mt5.TIMEFRAME_M5,
    "M3": mt5.TIMEFRAME_M3,
}


class MT5MarketDataProvider(MarketDataProvider):
    """Strictly read-only MT5 Demo adapter with auto-reconnect and suffix resolution."""

    def __init__(self, broker_tz_mode: str = "NY_PLUS_7", fixed_utc_offset: int = 2) -> None:
        self.broker_tz_mode = broker_tz_mode
        self.fixed_utc_offset = fixed_utc_offset
        self._resolved: Dict[str, str] = {}
        self._digits: Dict[str, int] = {}

    def connect(self) -> bool:
        for attempt in range(1, 4):
            if mt5.initialize():
                acct = mt5.account_info()
                if acct:
                    mode = "DEMO" if acct.trade_mode == 0 else "LIVE/CONTEST"
                    log.info("MT5 connected (READ-ONLY): server=%s mode=%s", acct.server, mode)
                return True
            log.warning("MT5 connect attempt %d failed: %s", attempt, mt5.last_error())
            time.sleep(2 * attempt)
        return False

    def is_connected(self) -> bool:
        return mt5.terminal_info() is not None and mt5.account_info() is not None

    def disconnect(self) -> None:
        mt5.shutdown()

    def _broker_epoch_to_utc(self, epoch_sec: int) -> datetime:
        srv_naive = datetime.fromtimestamp(int(epoch_sec), tz=timezone.utc).replace(tzinfo=None)
        if self.broker_tz_mode == "NY_PLUS_7":
            return (srv_naive - timedelta(hours=7)).replace(tzinfo=NY_TZ).astimezone(UTC_TZ)
        if self.broker_tz_mode == "FIXED":
            return (srv_naive - timedelta(hours=self.fixed_utc_offset)).replace(tzinfo=UTC_TZ)
        return srv_naive.replace(tzinfo=ZoneInfo(self.broker_tz_mode)).astimezone(UTC_TZ)

    def resolve_symbol(self, canonical: str, aliases: List[str]) -> Optional[str]:
        if canonical in self._resolved:
            return self._resolved[canonical]
        all_syms = [s.name for s in (mt5.symbols_get() or [])]
        lmap = {s.lower(): s for s in all_syms}
        chosen = None
        for al in aliases:
            if al.lower() in lmap:
                chosen = lmap[al.lower()]
                break
        if not chosen:
            for al in aliases:
                if len(al) < 3:
                    continue
                pref = sorted([s for s in all_syms if s.lower().startswith(al.lower())], key=len)
                if pref:
                    chosen = pref[0]
                    break
        if chosen and mt5.symbol_select(chosen, True):
            self._resolved[canonical] = chosen
            info = mt5.symbol_info(chosen)
            self._digits[canonical] = int(info.digits) if info else 5
            return chosen
        return None

    def get_latest_tick(self, canonical: str, price_convention: str = "BID") -> Optional[MarketTick]:
        bsym = self._resolved.get(canonical)
        if not bsym:
            return None
        tick = mt5.symbol_info_tick(bsym)
        if tick is None or tick.bid <= 0:
            return None
        t_utc = self._broker_epoch_to_utc(int(tick.time))
        bid, ask = float(tick.bid), float(tick.ask)
        px = (bid + ask) / 2.0 if price_convention == "MID" else (ask if price_convention == "ASK" else bid)
        return MarketTick(canonical, t_utc, bid, ask, max(0.0, ask - bid), px, self._digits.get(canonical, 5))

    def get_recent_ticks(self, canonical: str, since_utc: datetime, price_convention: str = "BID") -> List[MarketTick]:
        bsym = self._resolved.get(canonical)
        if not bsym:
            return []
        ticks = mt5.copy_ticks_from(bsym, since_utc.replace(tzinfo=None) - timedelta(hours=1), 200, mt5.COPY_TICKS_INFO)
        if ticks is None or len(ticks) == 0:
            latest = self.get_latest_tick(canonical, price_convention)
            return [latest] if latest else []
        out: List[MarketTick] = []
        digits = self._digits.get(canonical, 5)
        for tk in ticks:
            t_utc = self._broker_epoch_to_utc(int(tk["time"]))
            if t_utc < since_utc:
                continue
            bid, ask = float(tk["bid"]), float(tk["ask"])
            if bid <= 0:
                continue
            px = (bid + ask) / 2.0 if price_convention == "MID" else (ask if price_convention == "ASK" else bid)
            out.append(MarketTick(canonical, t_utc, bid, ask, max(0.0, ask - bid), px, digits))
        return out

    def get_candles(self, canonical: str, timeframe: str, count: int = 200) -> List[Candle]:
        bsym = self._resolved.get(canonical)
        mt5_tf = MT5_TF_MAP.get(timeframe)
        if not bsym or mt5_tf is None:
            return []
        rates = mt5.copy_rates_from_pos(bsym, mt5_tf, 0, count)
        if rates is None or len(rates) == 0:
            return []
        step = TF_SECONDS[timeframe]
        now_utc = datetime.now(timezone.utc)
        out: List[Candle] = []
        for idx, r in enumerate(rates):
            o_utc = self._broker_epoch_to_utc(int(r["time"]))
            c_utc = o_utc + timedelta(seconds=step)
            closed = (idx < len(rates) - 1) or (c_utc <= now_utc)
            out.append(Candle(o_utc, c_utc, float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["tick_volume"]), closed))
        return out