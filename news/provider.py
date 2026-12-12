from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import List


@dataclass
class EconomicEvent:
    event_id: str
    title: str
    currency: str
    impact: str
    time_utc: datetime
    affected_assets: List[str]


class NewsProvider(ABC):
    @abstractmethod
    def is_enabled(self) -> bool: ...

    @abstractmethod
    def get_upcoming_events(self, horizon_hours: int = 24) -> List[EconomicEvent]: ...


class DisabledNewsProvider(NewsProvider):
    """Default V1.0 news provider (NEWS_ENABLED=false)."""

    def is_enabled(self) -> bool:
        return False

    def get_upcoming_events(self, horizon_hours: int = 24) -> List[EconomicEvent]:
        return []