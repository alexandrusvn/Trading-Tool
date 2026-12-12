from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional


class ChecklistStatus(str, Enum):
    TRUE = "TRUE"
    FALSE = "FALSE"
    UNKNOWN = "UNKNOWN"
    NOT_EVALUATED = "NOT_EVALUATED"


class StructureBias(str, Enum):
    BULLISH = "BULLISH"
    BEARISH = "BEARISH"
    NEUTRAL = "NEUTRAL"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class ZoneState(str, Enum):
    ACTIVE_UNTOUCHED = "ACTIVE_UNTOUCHED"
    APPROACHING = "APPROACHING"
    FIRST_TOUCH = "FIRST_TOUCH"
    PARTIALLY_MITIGATED = "PARTIALLY_MITIGATED"
    CE_REACHED = "CE_REACHED"
    FULLY_MITIGATED = "FULLY_MITIGATED"
    INVALIDATED = "INVALIDATED"
    EXPIRED = "EXPIRED"


class AlertEventType(str, Enum):
    APPROACHING_LEVEL = "APPROACHING_LEVEL"
    LEVEL_REACHED = "LEVEL_REACHED"
    LIQUIDITY_SWEEP = "LIQUIDITY_SWEEP"
    STRUCTURAL_REACTION = "STRUCTURAL_REACTION"
    INVALIDATION = "INVALIDATION"
    SYSTEM_STATUS = "SYSTEM_STATUS"


class AlertPriority(str, Enum):
    HIGH = "HIGH"
    STANDARD = "STANDARD"
    INFORMATIONAL = "INFORMATIONAL"


@dataclass
class Candle:
    time_utc: datetime
    close_time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    is_closed: bool = True


@dataclass
class MarketTick:
    symbol: str
    time_utc: datetime
    bid: float
    ask: float
    spread: float
    price: float
    digits: int = 5


@dataclass
class CandleContextSummary:
    timeframe: str
    reference_range_label: str
    open: float
    high: float
    low: float
    current_price: float
    prev_closed_direction: str
    forming_direction: str
    is_forming_provisional: bool
    midpoint: float
    distance_from_open: float
    distance_from_high: float
    distance_from_low: float
    range_position_pct: Optional[float]
    zone_position: str
    data_available: bool = True


@dataclass
class StructureSnapshot:
    timeframe: str
    bias: StructureBias
    last_event: str
    swing_sequence: str
    last_swing_high: Optional[float]
    last_swing_low: Optional[float]
    evidence: str


@dataclass
class FVGZone:
    zone_id: str
    asset: str
    timeframe: str
    direction: str
    upper: float
    lower: float
    ce_50: float
    proximal: float
    distal: float
    gap_size: float
    atr_ratio: float
    formed_at_utc: datetime
    state: ZoneState = ZoneState.ACTIVE_UNTOUCHED
    mitigation_pct: float = 0.0
    touch_count: int = 0
    last_touch_utc: Optional[datetime] = None
    distance_from_price: float = 0.0
    is_watched: bool = False
    alert_enabled: bool = True
    first_touch_notified: bool = False
    price_currently_inside: bool = False


@dataclass
class MarketLevel:
    level_id: str
    asset: str
    category: str
    label: str
    price: float
    upper: Optional[float] = None
    lower: Optional[float] = None
    timeframe: str = "D1"
    swept: bool = False
    reclaimed: bool = False
    is_custom: bool = False
    is_watched: bool = False
    alert_enabled: bool = False


@dataclass
class AlertEvent:
    alert_id: str
    asset: str
    broker_symbol: str
    event_type: AlertEventType
    priority: AlertPriority
    timeframe: str
    title: str
    zone_id: Optional[str]
    zone_label: str
    zone_low: Optional[float]
    zone_high: Optional[float]
    current_price: float
    bid: float
    ask: float
    spread: float
    touch_quality: str
    session_name: str
    time_utc: datetime
    time_rome_str: str
    overall_context: str
    checklist: Dict[str, str]
    suppressed: bool = False
    suppression_reason: str = ""
    acknowledged: bool = False
    snoozed_until_utc: Optional[datetime] = None
    metadata: Dict[str, Any] = field(default_factory=dict)