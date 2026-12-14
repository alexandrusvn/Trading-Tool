from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Tuple
from zoneinfo import ZoneInfo

UTC_TZ = ZoneInfo("UTC")
NY_TZ = ZoneInfo("America/New_York")
ROME_TZ = ZoneInfo("Europe/Rome")
LONDON_TZ = ZoneInfo("Europe/London")


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("Naive datetime rejected — store all timestamps as timezone-aware UTC.")
    return dt.astimezone(UTC_TZ)


def format_rome(dt_utc: datetime, display_tz: str = "Europe/Rome") -> str:
    local = ensure_utc(dt_utc).astimezone(ZoneInfo(display_tz))
    return local.strftime(f"%Y-%m-%d %H:%M:%S {display_tz} (%Z)")


def format_short_rome(dt_utc: datetime, display_tz: str = "Europe/Rome") -> str:
    local = ensure_utc(dt_utc).astimezone(ZoneInfo(display_tz))
    return f"{local.strftime('%H:%M')} {display_tz}"


def is_fx_cfd_market_open(dt_utc: datetime) -> Tuple[bool, str]:
    """FX/CFD market hours: closed Fri 17:00 NY through Sun 17:00 NY."""
    ny = ensure_utc(dt_utc).astimezone(NY_TZ)
    wd = ny.weekday()
    if wd == 5 or (wd == 4 and ny.hour >= 17) or (wd == 6 and ny.hour < 17):
        return False, "WEEKEND_CLOSED"
    return True, "MARKET_OPEN"


def _parse_hhmm(s: str) -> time:
    h, m = s.split(":")
    return time(int(h), int(m))


def _in_window(t: time, start: time, end: time) -> bool:
    return (start <= t < end) if start <= end else (t >= start or t < end)


def evaluate_session_state(dt_utc: datetime, sessions_cfg: Dict[str, Any]) -> Dict[str, Any]:
    u = ensure_utc(dt_utc)
    market_open, market_status = is_fx_cfd_market_open(u)
    disp_tz = sessions_cfg.get("display_timezone", "Europe/Rome")
    all_hours = bool(sessions_cfg.get("all_market_hours_monitoring", False))
    off_session_notify = bool(sessions_cfg.get("off_session_notify", False))

    active_sessions: List[str] = []
    in_named_session = False
    notify_eligible = False

    if market_open:
        for key, w in sessions_cfg.get("windows", {}).items():
            tz = ZoneInfo(w.get("tz", "America/New_York"))
            if _in_window(u.astimezone(tz).time(), _parse_hhmm(w["start"]), _parse_hhmm(w["end"])):
                active_sessions.append(w.get("label", key))
                if key != "US_CASH_OPEN_MARKER":
                    in_named_session = True
                    if w.get("notify_enabled", False):
                        notify_eligible = True
        if all_hours or (off_session_notify and not in_named_session):
            notify_eligible = True

    if not market_open:
        primary = "Market Closed"
    elif active_sessions:
        primary = active_sessions[0]
    else:
        primary = "Off-Session (Alerts ON)" if notify_eligible else "Off-Session (Context Only)"

    return {
        "utc": u.isoformat(),
        "rome": format_rome(u, disp_tz),
        "ny": u.astimezone(NY_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        "london": u.astimezone(LONDON_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        "market_open": market_open,
        "market_status": market_status,
        "in_named_session": in_named_session,
        "off_session_notify": off_session_notify,
        "active_sessions": active_sessions,
        "primary_session": primary,
        "notify_eligible": market_open and notify_eligible,
        "upcoming": upcoming_session_boundaries(u, sessions_cfg),
    }


def upcoming_session_boundaries(dt_utc: datetime, sessions_cfg: Dict[str, Any]) -> List[Dict[str, str]]:
    u = ensure_utc(dt_utc)
    disp_tz = ZoneInfo(sessions_cfg.get("display_timezone", "Europe/Rome"))
    rows: List[Dict[str, str]] = []
    for key, w in sessions_cfg.get("windows", {}).items():
        tz = ZoneInfo(w.get("tz", "America/New_York"))
        ref_date = u.astimezone(tz).date()
        st, en = _parse_hhmm(w["start"]), _parse_hhmm(w["end"])
        start_dt = datetime.combine(ref_date, st, tzinfo=tz)
        end_dt = datetime.combine(ref_date + (timedelta(days=1) if en <= st else timedelta(0)), en, tzinfo=tz)
        if end_dt.astimezone(UTC_TZ) <= u:
            start_dt += timedelta(days=1)
            end_dt += timedelta(days=1)
        while start_dt.weekday() in (5, 6):
            start_dt += timedelta(days=1)
            end_dt += timedelta(days=1)
        rows.append({
            "key": key,
            "label": w.get("label", key),
            "notify_enabled": str(bool(w.get("notify_enabled", False))),
            "ny_window": f"{start_dt.strftime('%a %H:%M')}–{end_dt.strftime('%H:%M %Z')}",
            "rome_window": f"{start_dt.astimezone(disp_tz).strftime('%a %d %b %H:%M')}–{end_dt.astimezone(disp_tz).strftime('%H:%M %Z')}",
        })
    return rows


def get_trading_day_ny(dt_utc: datetime) -> str:
    ny = ensure_utc(dt_utc).astimezone(NY_TZ)
    return (ny.date() + timedelta(days=1)).isoformat() if ny.hour >= 18 else ny.date().isoformat()