from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from core.models import Candle, MarketTick

TF_SECONDS = {
    "W1": 604800,
    "D1": 86400,
    "H4": 14400,
    "H1": 3600,
    "M15": 900,
    "M5": 300,
    "M3": 180,
}


class MarketDataProvider(ABC):
    """Read-only market data interface. No order-execution methods by design."""

    @abstractmethod
    def connect(self) -> bool: ...

    @abstractmethod
    def is_connected(self) -> bool: ...

    @abstractmethod
    def disconnect(self) -> None: ...

    @abstractmethod
    def resolve_symbol(self, canonical: str, aliases: List[str]) -> Optional[str]: ...

    @abstractmethod
    def get_latest_tick(self, canonical: str, price_convention: str = "BID") -> Optional[MarketTick]: ...

    @abstractmethod
    def get_recent_ticks(self, canonical: str, since_utc: datetime, price_convention: str = "BID") -> List[MarketTick]: ...

    @abstractmethod
    def get_candles(self, canonical: str, timeframe: str, count: int = 200) -> List[Candle]: ...


class CandleCache:
    """Caches HTF candles and refreshes automatically on candle closure or TTL expiry."""

    def __init__(self) -> None:
        self._store: Dict[Tuple[str, str], Tuple[datetime, List[Candle]]] = {}

    def get_or_fetch(
        self,
        provider: MarketDataProvider,
        canonical: str,
        timeframe: str,
        count: int,
        now_utc: Optional[datetime] = None,
        force_refresh: bool = False,
    ) -> List[Candle]:
        now = now_utc or datetime.now(timezone.utc)
        key = (canonical, timeframe)
        step = TF_SECONDS.get(timeframe, 300)
        ttl = min(max(step // 10, 15), 300)

        if not force_refresh and key in self._store:
            fetched_at, cached = self._store[key]
            last_close = cached[-1].close_time_utc if cached else fetched_at
            if (now - fetched_at).total_seconds() < ttl and now < last_close:
                return cached

        candles = provider.get_candles(canonical, timeframe, count)
        if candles:
            self._store[key] = (now, candles)
        return candles