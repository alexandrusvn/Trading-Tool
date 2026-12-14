import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from config.settings import AppSettings, apply_runtime_overrides

from analysis.candle_context import compute_candle_context
from analysis.fair_value_gaps import detect_and_update_fvgs
from analysis.levels_and_checklist import (
    build_automatic_checklist,
    compute_session_ranges_and_levels,
    detect_liquidity_sweep_reclaims,
)
from analysis.market_structure import analyze_timeframe_structure, summarize_directional_context
from config.settings import AppSettings
from core.clock import evaluate_session_state, format_short_rome
from core.models import (
    AlertEvent,
    AlertEventType,
    AlertPriority,
    ChecklistStatus,
    FVGZone,
    MarketLevel,
    MarketTick,
    ZoneState,
)
from data.provider import CandleCache, MarketDataProvider
from notifications.telegram import NotificationProvider
from storage.database import TradingToolDB

log = logging.getLogger("trading_tool.scanner")


def detect_zone_touch(prev_price: Optional[float], cur_price: float, lower: float, upper: float) -> Tuple[bool, str]:
    if lower <= cur_price <= upper:
        return True, "EXACT_TOUCH"
    if prev_price is not None and (
        (prev_price < lower and cur_price > upper) or (prev_price > upper and cur_price < lower)
    ):
        return True, "JUMPED_ACROSS_UNCONFIRMED"
    return False, "NO_TOUCH"


class SingleInstanceLock:
    def __init__(self, lock_path: str) -> None:
        self.lock_path = lock_path
        self._acquired = False

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.lock_path) or ".", exist_ok=True)
        if os.path.exists(self.lock_path):
            try:
                old_pid = int(open(self.lock_path, "r", encoding="utf-8").read().strip())
                os.kill(old_pid, 0)
                return False
            except (ValueError, ProcessLookupError, PermissionError, OSError):
                pass
        with open(self.lock_path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        self._acquired = True
        return True

    def release(self) -> None:
        if self._acquired and os.path.exists(self.lock_path):
            try:
                os.remove(self.lock_path)
            except OSError:
                pass
            self._acquired = False


class MarketScanner:
    def __init__(
        self,
        settings: AppSettings,
        provider: MarketDataProvider,
        db: TradingToolDB,
        notifier: NotificationProvider,
        on_broadcast: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.settings = settings
        self.provider = provider
        self.db = db
        self.notifier = notifier
        self.on_broadcast = on_broadcast
        self.cache = CandleCache()

        self.zones_by_asset: Dict[str, Dict[str, FVGZone]] = {}
        self.prev_price_by_asset: Dict[str, float] = {}
        self.last_tick_utc_by_asset: Dict[str, datetime] = {}
        self.cooldown_map: Dict[Tuple[str, str], datetime] = {}
        self.latest_snapshots: Dict[str, Dict[str, Any]] = {}
        self.connected = False
        self.data_stale = False
        self._warmed_up = False

        self._restore_persisted_zones()
        self.notified_sweep_ids: set = set(self.db.get_kv("notified_sweep_ids", []) or [])

    def _restore_persisted_zones(self) -> None:
        for zid, row in self.db.load_all_zones_state().items():
            asset = row["asset"]
            self.zones_by_asset.setdefault(asset, {})[zid] = FVGZone(
                zone_id=zid,
                asset=asset,
                timeframe=row["timeframe"],
                direction=row["direction"],
                upper=row["upper"],
                lower=row["lower"],
                ce_50=(row["upper"] + row["lower"]) / 2.0,
                proximal=row["upper"] if row["direction"] == "BULLISH" else row["lower"],
                distal=row["lower"] if row["direction"] == "BULLISH" else row["upper"],
                gap_size=row["upper"] - row["lower"],
                atr_ratio=0.0,
                formed_at_utc=datetime.now(timezone.utc),
                state=ZoneState(row["state"]),
                mitigation_pct=row["mitigation_pct"],
                touch_count=row["touch_count"],
                is_watched=bool(row["is_watched"]),
                alert_enabled=bool(row["alert_enabled"]),
                first_touch_notified=bool(row["first_touch_notified"]),
                price_currently_inside=bool(row["price_currently_inside"]),
            )

    def is_paused(self) -> bool:
        return bool(self.db.get_kv("monitoring_paused", False))

    def is_asset_muted(self, asset: str) -> bool:
        return asset in (self.db.get_kv("muted_assets", []) or [])

    def scan_once(self, now_utc: Optional[datetime] = None, warmup_only: bool = False) -> List[AlertEvent]:
        now = now_utc or datetime.now(timezone.utc)
        apply_runtime_overrides(self.settings, self.db.get_kv("runtime_settings_overrides", {}))
        if not self.provider.is_connected():
            self.connected = self.provider.connect()
            if not self.connected:
                self.data_stale = True
                return []
        self.connected = True

        session_info = evaluate_session_state(now, self.settings.sessions)
        rules = self.settings.alert_rules
        notif_cfg = rules.get("notifications", {})
        fvg_cfg = rules.get("fvg", {})
        sweep_cfg = rules.get("liquidity_sweeps", {})
        px_conv = rules.get("price_convention", "BID")
        cooldown_sec = int(notif_cfg.get("cooldown_seconds_per_asset_event", 300))

        emitted: List[AlertEvent] = []
        any_fresh = False

        for asset, acfg in self.settings.assets.items():
            if not acfg.get("enabled", True):
                continue
            bsym = self.provider.resolve_symbol(asset, acfg.get("aliases", [acfg["broker_symbol"]]))
            if not bsym:
                continue

            prev_t = self.last_tick_utc_by_asset.get(asset)
            ticks = self.provider.get_recent_ticks(asset, prev_t, px_conv) if prev_t else []
            if not ticks:
                latest_tk = self.provider.get_latest_tick(asset, px_conv)
                ticks = [latest_tk] if latest_tk else []
            if not ticks:
                continue

            tick: MarketTick = ticks[-1]
            is_stale = session_info["market_open"] and (
                (now - tick.time_utc).total_seconds() > self.settings.stale_data_seconds
            )
            if not is_stale:
                any_fresh = True

            # Fetch cached multi-timeframe candles
            w1 = self.cache.get_or_fetch(self.provider, asset, "W1", 60, now)
            d1 = self.cache.get_or_fetch(self.provider, asset, "D1", 90, now)
            h4 = self.cache.get_or_fetch(self.provider, asset, "H4", 180, now)
            h1 = self.cache.get_or_fetch(self.provider, asset, "H1", 220, now)
            m15 = self.cache.get_or_fetch(self.provider, asset, "M15", 160, now)
            m5 = self.cache.get_or_fetch(self.provider, asset, "M5", 160, now)

            # 1. Candle Context (W1, D1, H4, H1)
            eq_tol = float(rules.get("equilibrium_tolerance_pct", 5.0))
            w1_ctx = compute_candle_context("W1", w1, tick.price, eq_tol)
            d1_ctx = compute_candle_context("D1", d1, tick.price, eq_tol)
            h4_ctx = compute_candle_context("H4", h4, tick.price, eq_tol)
            h1_ctx = compute_candle_context("H1", h1, tick.price, eq_tol)

            # 2. Confirmed Market Structure & Directional Context
            pl, pr = int(rules.get("pivot_left_bars", 3)), int(rules.get("pivot_right_bars", 3))
            choch = bool(rules.get("enable_choch", True))
            w1_s, _ = analyze_timeframe_structure("W1", w1, pl, pr, choch)
            d1_s, _ = analyze_timeframe_structure("D1", d1, pl, pr, choch)
            h4_s, _ = analyze_timeframe_structure("H4", h4, pl, pr, choch)
            h1_s, _ = analyze_timeframe_structure("H1", h1, pl, pr, choch)
            bias = summarize_directional_context(
                w1_s, d1_s, h4_s, h1_s, w1_ctx.forming_direction, d1_ctx.forming_direction
            )

            # 3. H1 & H4 Fair Value Gaps
            existing = self.zones_by_asset.setdefault(asset, {})
            h1_fvgs = detect_and_update_fvgs(
                asset,
                "H1",
                h1,
                tick.price,
                existing,
                min_atr_ratio=float(fvg_cfg.get("min_atr_ratio", 0.10)),
                max_age_hours=int(fvg_cfg.get("max_age_hours_h1", 72)),
                invalidation_requires_close=bool(fvg_cfg.get("invalidation_requires_close_beyond_distal", True)),
                approaching_atr_dist=float(fvg_cfg.get("approaching_atr_distance", 0.25)),
                now_utc=now,
            )
            h4_fvgs = detect_and_update_fvgs(
                asset,
                "H4",
                h4,
                tick.price,
                existing,
                min_atr_ratio=float(fvg_cfg.get("min_atr_ratio", 0.10)),
                max_age_hours=int(fvg_cfg.get("max_age_hours_h4", 240)),
                invalidation_requires_close=bool(fvg_cfg.get("invalidation_requires_close_beyond_distal", True)),
                approaching_atr_dist=float(fvg_cfg.get("approaching_atr_distance", 0.25)),
                now_utc=now,
            )
            all_fvgs = h1_fvgs + h4_fvgs
            for z in all_fvgs:
                existing[z.zone_id] = z

            # 4. Key Liquidity Levels + Custom Levels + Closed-M5 Sweep/Reclaim Detection
            levels, sweep_flags = compute_session_ranges_and_levels(
                asset, w1, d1, h4, h1, m15, tick.price, now
            )
            for cl in self.db.list_custom_levels(asset):
                levels.append(
                    MarketLevel(
                        cl["level_id"],
                        asset,
                        "CUSTOM",
                        cl["label"],
                        cl["price"],
                        cl["upper"],
                        cl["lower"],
                        "CUSTOM",
                        is_custom=True,
                        is_watched=bool(cl["is_watched"]),
                        alert_enabled=bool(cl["alert_enabled"]),
                    )
                )

            detected_sweeps = detect_liquidity_sweep_reclaims(
                asset=asset,
                levels=levels,
                m5_candles=m5,
                now_utc=now,
                enabled_categories=sweep_cfg.get("categories"),
                min_penetration_atr_mult=float(sweep_cfg.get("min_penetration_atr_mult", 0.10)),
                max_reclaim_bars=int(sweep_cfg.get("max_reclaim_bars", 3)),
                require_reclaim=bool(sweep_cfg.get("require_reclaim", True)),
            )

            # Startup warmup: seed state without spamming historical touches or sweeps
            if warmup_only or not self._warmed_up:
                for z in all_fvgs:
                    if z.lower <= tick.price <= z.upper:
                        z.price_currently_inside = True
                        z.first_touch_notified = True
                    self._persist_zone(z)
                for sw in detected_sweeps:
                    self._mark_sweep_notified(sw.sweep_id)
                self.prev_price_by_asset[asset] = tick.price
                self.last_tick_utc_by_asset[asset] = tick.time_utc
                self._store_snapshot(
                    asset, bsym, acfg, tick, w1_ctx, d1_ctx, h4_ctx, h1_ctx,
                    w1_s, d1_s, h4_s, h1_s, bias, all_fvgs, levels, is_stale,
                )
                continue

            # Stale data guard
            if is_stale:
                self._store_snapshot(
                    asset, bsym, acfg, tick, w1_ctx, d1_ctx, h4_ctx, h1_ctx,
                    w1_s, d1_s, h4_s, h1_s, bias, all_fvgs, levels, True,
                )
                continue

            # 5. Live Tick FVG Touch Detection
            prev_px = self.prev_price_by_asset.get(asset)
            touched_h1: List[Tuple[FVGZone, str]] = []
            touched_h4: List[Tuple[FVGZone, str]] = []

            for z in all_fvgs:
                if not z.alert_enabled or z.state in (
                    ZoneState.INVALIDATED,
                    ZoneState.FULLY_MITIGATED,
                    ZoneState.EXPIRED,
                ):
                    z.price_currently_inside = False
                    self._persist_zone(z)
                    continue

                hit, quality, scan_prev = False, "NO_TOUCH", prev_px
                for tk in ticks:
                    h_i, q_i = detect_zone_touch(scan_prev, tk.price, z.lower, z.upper)
                    scan_prev = tk.price
                    if h_i:
                        hit, quality = True, q_i
                        break

                currently_in = z.lower <= tick.price <= z.upper
                was_inside = z.price_currently_inside
                z.price_currently_inside = currently_in

                if hit and not was_inside:
                    if (not z.first_touch_notified) or bool(notif_cfg.get("reentry_alerts", False)):
                        z.touch_count += 1
                        z.last_touch_utc = now
                        (touched_h1 if z.timeframe == "H1" else touched_h4).append((z, quality))
                self._persist_zone(z)

            crt_hi = next((lv.price for lv in levels if lv.category == "H4_CRT_HIGH"), None)
            crt_lo = next((lv.price for lv in levels if lv.category == "H4_CRT_LOW"), None)
            crt_txt = f"{crt_lo:.5g}–{crt_hi:.5g}" if (crt_hi and crt_lo) else "UNKNOWN"

            # 6. H1 / H4 FVG Level-Reached Alerts (with H1+H4 overlap bundling)
            if (touched_h1 or touched_h4) and notif_cfg.get("level_reached", True):
                combine = bool(notif_cfg.get("combine_overlapping_h1_h4", True))
                groups: List[Tuple[FVGZone, str, bool, bool, str]] = []
                if combine and touched_h1 and touched_h4:
                    z1, q1 = touched_h1[0]
                    z4, _ = touched_h4[0]
                    groups.append((z1, q1, True, True, f"Overlapping {z4.direction.title()} H4 + H1 FVG"))
                else:
                    for z, q in touched_h1:
                        groups.append((z, q, True, False, f"H1 {z.direction.title()} FVG"))
                    for z, q in touched_h4:
                        groups.append((z, q, False, True, f"H4 {z.direction.title()} FVG"))

                any_liq = any(v == ChecklistStatus.TRUE for v in sweep_flags.values())

                for z, quality, is_h1, is_h4, zlabel in groups:
                    is_first = not z.first_touch_notified
                    priority = (
                        AlertPriority.HIGH
                        if ((is_h1 and is_h4) or any_liq or (z.is_watched and is_first))
                        else AlertPriority.STANDARD
                    )
                    ck = build_automatic_checklist(
                        w1_ctx, d1_ctx, w1_s, d1_s, h4_s, h1_s, bias,
                        is_h1, is_h4, is_first, sweep_flags, session_info["primary_session"], crt_txt,
                    )
                    suppressed, reason = self._check_suppression(
                        asset, AlertEventType.LEVEL_REACHED.value, session_info, cooldown_sec, now
                    )
                    aid = f"AL_{asset}_{hashlib.sha1(f'{z.zone_id}|{int(now.timestamp())}'.encode()).hexdigest()[:10].upper()}"
                    ev = AlertEvent(
                        aid, asset, bsym, AlertEventType.LEVEL_REACHED, priority,
                        ("H1+H4" if (is_h1 and is_h4) else z.timeframe),
                        f"{asset} — {zlabel} Reached", z.zone_id, zlabel, z.lower, z.upper,
                        tick.price, tick.bid, tick.ask, tick.spread, quality,
                        session_info["primary_session"], now,
                        format_short_rome(now, self.settings.display_timezone),
                        bias["summary"], ck, suppressed, reason,
                    )
                    self._record_and_send(ev, acfg.get("tradingview_symbol", asset))
                    if not suppressed:
                        z.first_touch_notified = True
                        self._persist_zone(z)
                        if is_h1 and is_h4:
                            for z4_obj, _ in touched_h4:
                                z4_obj.first_touch_notified = True
                                self._persist_zone(z4_obj)
                        self.cooldown_map[(asset, AlertEventType.LEVEL_REACHED.value)] = now
                        emitted.append(ev)

            # 7. Liquidity Sweep & Reclaim Alerts (Asian H/L, London H/L, PDH/PDL)
            if detected_sweeps and notif_cfg.get("liquidity_sweep", True):
                prio_cats = set(sweep_cfg.get("priority_categories", ["PDH", "PDL", "ASIAN_HIGH", "ASIAN_LOW"]))
                flag_map = {
                    "ASIAN_HIGH": "asian_high_swept",
                    "ASIAN_LOW": "asian_low_swept",
                    "LONDON_HIGH": "london_high_swept",
                    "LONDON_LOW": "london_low_swept",
                    "PDH": "pdh_swept",
                    "PDL": "pdl_swept",
                }

                for sw in detected_sweeps:
                    if sw.sweep_id in self.notified_sweep_ids:
                        continue
                    if sw.category in flag_map:
                        sweep_flags[flag_map[sw.category]] = ChecklistStatus.TRUE

                    in_h1_fvg = any(z.timeframe == "H1" and z.lower <= tick.price <= z.upper for z in all_fvgs)
                    in_h4_fvg = any(z.timeframe == "H4" and z.lower <= tick.price <= z.upper for z in all_fvgs)
                    priority = (
                        AlertPriority.HIGH
                        if (sw.category in prio_cats or in_h1_fvg or in_h4_fvg)
                        else AlertPriority.STANDARD
                    )

                    ck = build_automatic_checklist(
                        w1_ctx, d1_ctx, w1_s, d1_s, h4_s, h1_s, bias,
                        in_h1_fvg, in_h4_fvg, None, sweep_flags, session_info["primary_session"], crt_txt,
                    )
                    suppressed, reason = self._check_suppression(
                        asset, AlertEventType.LIQUIDITY_SWEEP.value, session_info, cooldown_sec, now
                    )
                    aid = f"AL_{asset}_{hashlib.sha1(f'{sw.sweep_id}|{int(now.timestamp())}'.encode()).hexdigest()[:10].upper()}"
                    zlabel = f"{sw.label} Sweep & Reclaim ({sw.direction.title()})"
                    ev = AlertEvent(
                        aid, asset, bsym, AlertEventType.LIQUIDITY_SWEEP, priority,
                        sweep_cfg.get("confirm_timeframe", "M5"), f"{asset} — {zlabel}",
                        sw.sweep_id, zlabel, min(sw.level_price, sw.sweep_extreme),
                        max(sw.level_price, sw.sweep_extreme), tick.price, tick.bid, tick.ask,
                        tick.spread, "SWEEP_RECLAIM" if sw.reclaimed else "RAW_SWEEP",
                        session_info["primary_session"], now,
                        format_short_rome(now, self.settings.display_timezone),
                        bias["summary"], ck, suppressed, reason,
                        metadata={
                            "category": sw.category,
                            "direction": sw.direction,
                            "level_price": sw.level_price,
                            "sweep_extreme": sw.sweep_extreme,
                            "penetration": sw.penetration,
                            "reclaim_close": sw.reclaim_close,
                            "reclaim_bars": sw.reclaim_bars,
                        },
                    )
                    self._record_and_send(ev, acfg.get("tradingview_symbol", asset))
                    self._mark_sweep_notified(sw.sweep_id)
                    if not suppressed:
                        self.cooldown_map[(asset, AlertEventType.LIQUIDITY_SWEEP.value)] = now
                        emitted.append(ev)

            self.prev_price_by_asset[asset] = tick.price
            self.last_tick_utc_by_asset[asset] = tick.time_utc
            self._store_snapshot(
                asset, bsym, acfg, tick, w1_ctx, d1_ctx, h4_ctx, h1_ctx,
                w1_s, d1_s, h4_s, h1_s, bias, all_fvgs, levels, False,
            )

        self._warmed_up = True
        self.data_stale = session_info["market_open"] and (not any_fresh)
        self.db.set_kv("scanner_heartbeat_utc", now.isoformat())
        if self.on_broadcast:
            self.on_broadcast(
                {
                    "type": "snapshot_update",
                    "session": session_info,
                    "data_stale": self.data_stale,
                    "assets": self.latest_snapshots,
                }
            )
        return emitted

    def _check_suppression(
        self, asset: str, event_type: str, session_info: Dict[str, Any], cooldown_sec: int, now: datetime
    ) -> Tuple[bool, str]:
        if self.is_paused():
            return True, "MONITORING_PAUSED"
        if self.is_asset_muted(asset):
            return True, "ASSET_MUTED"
        if not session_info["notify_eligible"]:
            return True, f"OUTSIDE_NOTIFY_WINDOW:{session_info['primary_session']}"
        last_sent = self.cooldown_map.get((asset, event_type))
        if last_sent and (now - last_sent).total_seconds() < cooldown_sec:
            return True, "COOLDOWN_ACTIVE"
        return False, ""

    def _record_and_send(self, ev: AlertEvent, tv_symbol: str) -> None:
        self.db.insert_alert(
            {
                "alert_id": ev.alert_id,
                "asset": ev.asset,
                "broker_symbol": ev.broker_symbol,
                "event_type": ev.event_type.value,
                "priority": ev.priority.value,
                "timeframe": ev.timeframe,
                "title": ev.title,
                "zone_id": ev.zone_id,
                "zone_label": ev.zone_label,
                "zone_low": ev.zone_low,
                "zone_high": ev.zone_high,
                "current_price": ev.current_price,
                "bid": ev.bid,
                "ask": ev.ask,
                "spread": ev.spread,
                "touch_quality": ev.touch_quality,
                "session_name": ev.session_name,
                "time_utc": ev.time_utc.isoformat(),
                "time_rome": ev.time_rome_str,
                "overall_context": ev.overall_context,
                "checklist_json": json.dumps(ev.checklist),
                "suppressed": int(ev.suppressed),
                "suppression_reason": ev.suppression_reason,
                "acknowledged": 0,
                "snoozed_until_utc": None,
                "metadata_json": json.dumps(ev.metadata),
            }
        )
        if not ev.suppressed:
            self.notifier.send_alert(ev, tv_symbol)

    def _persist_zone(self, z: FVGZone) -> None:
        self.db.save_zone_state(
            {
                "zone_id": z.zone_id,
                "asset": z.asset,
                "timeframe": z.timeframe,
                "direction": z.direction,
                "upper": z.upper,
                "lower": z.lower,
                "state": z.state.value,
                "mitigation_pct": z.mitigation_pct,
                "touch_count": z.touch_count,
                "first_touch_notified": int(z.first_touch_notified),
                "price_currently_inside": int(z.price_currently_inside),
                "is_watched": int(z.is_watched),
                "alert_enabled": int(z.alert_enabled),
                "last_touch_utc": z.last_touch_utc.isoformat() if z.last_touch_utc else None,
            }
        )

    def _mark_sweep_notified(self, sweep_id: str) -> None:
        if sweep_id not in self.notified_sweep_ids:
            self.notified_sweep_ids.add(sweep_id)
            self.db.set_kv("notified_sweep_ids", sorted(self.notified_sweep_ids)[-250:])

    def _store_snapshot(
        self, asset, bsym, acfg, tick, w1c, d1c, h4c, h1c, w1s, d1s, h4s, h1s, bias, fvgs, levels, stale
    ) -> None:
        active = [
            z for z in fvgs
            if z.state not in (ZoneState.INVALIDATED, ZoneState.FULLY_MITIGATED, ZoneState.EXPIRED)
        ]
        nearest = active[0] if active else None
        self.latest_snapshots[asset] = {
            "asset": asset,
            "display_name": acfg.get("display_name", asset),
            "broker_symbol": bsym,
            "instrument_type": acfg.get("instrument_type", "CFD"),
            "underlying_note": acfg.get("underlying_note", ""),
            "tradingview_symbol": acfg.get("tradingview_symbol", asset),
            "price": tick.price,
            "bid": tick.bid,
            "ask": tick.ask,
            "spread": tick.spread,
            "digits": tick.digits,
            "stale": stale,
            "muted": self.is_asset_muted(asset),
            "weekly_dir": w1c.forming_direction,
            "daily_dir": d1c.forming_direction,
            "h4_structure": h4s.bias.value,
            "h1_structure": h1s.bias.value,
            "overall_context": bias["summary"],
            "alignment": bias["alignment"],
            "nearest_poi": (
                f"{nearest.timeframe} {nearest.direction.title()} FVG ({nearest.lower:.5g}–{nearest.upper:.5g})"
                if nearest
                else "None"
            ),
            "distance_to_poi": round(nearest.distance_from_price, tick.digits) if nearest else None,
            "candles_context": {
                "W1": w1c.__dict__,
                "D1": d1c.__dict__,
                "H4": h4c.__dict__,
                "H1": h1c.__dict__,
            },
            "structures": {
                "W1": w1s.__dict__,
                "D1": d1s.__dict__,
                "H4": h4s.__dict__,
                "H1": h1s.__dict__,
            },
            "fvgs": [
                {
                    "zone_id": z.zone_id,
                    "timeframe": z.timeframe,
                    "direction": z.direction,
                    "upper": z.upper,
                    "lower": z.lower,
                    "ce_50": z.ce_50,
                    "atr_ratio": z.atr_ratio,
                    "state": z.state.value,
                    "mitigation_pct": z.mitigation_pct,
                    "touch_count": z.touch_count,
                    "distance": round(z.distance_from_price, tick.digits),
                    "is_watched": z.is_watched,
                    "alert_enabled": z.alert_enabled,
                }
                for z in fvgs
            ],
            "levels": [lv.__dict__ for lv in levels],
        }