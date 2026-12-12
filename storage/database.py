import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

MIGRATION_V1_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS zones_state (
    zone_id TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    direction TEXT NOT NULL,
    upper REAL NOT NULL,
    lower REAL NOT NULL,
    state TEXT NOT NULL,
    mitigation_pct REAL NOT NULL,
    touch_count INTEGER NOT NULL,
    first_touch_notified INTEGER NOT NULL DEFAULT 0,
    price_currently_inside INTEGER NOT NULL DEFAULT 0,
    is_watched INTEGER NOT NULL DEFAULT 0,
    alert_enabled INTEGER NOT NULL DEFAULT 1,
    last_touch_utc TEXT,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts_log (
    alert_id TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    broker_symbol TEXT NOT NULL,
    event_type TEXT NOT NULL,
    priority TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    title TEXT NOT NULL,
    zone_id TEXT,
    zone_label TEXT NOT NULL,
    zone_low REAL,
    zone_high REAL,
    current_price REAL NOT NULL,
    bid REAL NOT NULL,
    ask REAL NOT NULL,
    spread REAL NOT NULL,
    touch_quality TEXT NOT NULL,
    session_name TEXT NOT NULL,
    time_utc TEXT NOT NULL,
    time_rome TEXT NOT NULL,
    overall_context TEXT NOT NULL,
    checklist_json TEXT NOT NULL,
    suppressed INTEGER NOT NULL DEFAULT 0,
    suppression_reason TEXT DEFAULT '',
    acknowledged INTEGER NOT NULL DEFAULT 0,
    snoozed_until_utc TEXT,
    metadata_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS custom_levels (
    level_id TEXT PRIMARY KEY,
    asset TEXT NOT NULL,
    label TEXT NOT NULL,
    price REAL NOT NULL,
    upper REAL,
    lower REAL,
    is_watched INTEGER NOT NULL DEFAULT 1,
    alert_enabled INTEGER NOT NULL DEFAULT 1,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discretionary_journal (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id TEXT,
    asset TEXT NOT NULL,
    time_utc TEXT NOT NULL,
    checklist_json TEXT NOT NULL,
    decision TEXT NOT NULL,
    notes TEXT DEFAULT '',
    outcome_r REAL
);

CREATE TABLE IF NOT EXISTS kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
"""


class TradingToolDB:
    def __init__(self, db_path: str) -> None:
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self.db_path = db_path
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA busy_timeout=30000;")
            self.conn.executescript(MIGRATION_V1_SQL)
            self.conn.execute(
                "INSERT OR IGNORE INTO schema_migrations (version, applied_at_utc) VALUES (1, ?)",
                (datetime.now(timezone.utc).isoformat(),),
            )
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def save_zone_state(self, z: Dict[str, Any]) -> None:
        z = dict(z)
        z["updated_at_utc"] = datetime.now(timezone.utc).isoformat()
        cols = list(z.keys())
        ph = ",".join("?" for _ in cols)
        upd = ",".join(f"{c}=excluded.{c}" for c in cols if c != "zone_id")
        with self._lock:
            self.conn.execute(
                f"INSERT INTO zones_state ({','.join(cols)}) VALUES ({ph}) ON CONFLICT(zone_id) DO UPDATE SET {upd}",
                [z[c] for c in cols],
            )
            self.conn.commit()

    def load_all_zones_state(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM zones_state").fetchall()
        return {r["zone_id"]: dict(r) for r in rows}

    def set_zone_watched(self, zone_id: str, watched: bool) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE zones_state SET is_watched=?, updated_at_utc=? WHERE zone_id=?",
                (int(watched), datetime.now(timezone.utc).isoformat(), zone_id),
            )
            self.conn.commit()

    def insert_alert(self, a: Dict[str, Any]) -> None:
        cols = list(a.keys())
        with self._lock:
            self.conn.execute(
                f"INSERT OR REPLACE INTO alerts_log ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                [a[c] for c in cols],
            )
            self.conn.commit()

    def list_alerts(self, limit: int = 100, include_suppressed: bool = False) -> List[Dict[str, Any]]:
        where = "" if include_suppressed else "WHERE suppressed=0"
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM alerts_log {where} ORDER BY time_utc DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["checklist"] = json.loads(d.pop("checklist_json", "{}"))
            d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
            out.append(d)
        return out

    def acknowledge_alert(self, alert_id: str) -> None:
        with self._lock:
            self.conn.execute("UPDATE alerts_log SET acknowledged=1 WHERE alert_id=?", (alert_id,))
            self.conn.commit()

    def snooze_alert(self, alert_id: str, until_utc_iso: str) -> None:
        with self._lock:
            self.conn.execute("UPDATE alerts_log SET snoozed_until_utc=? WHERE alert_id=?", (until_utc_iso, alert_id))
            self.conn.commit()

    def get_alert_metrics(self) -> Dict[str, Any]:
        with self._lock:
            total = self.conn.execute("SELECT COUNT(*) FROM alerts_log").fetchone()[0]
            sent = self.conn.execute("SELECT COUNT(*) FROM alerts_log WHERE suppressed=0").fetchone()[0]
            acked = self.conn.execute("SELECT COUNT(*) FROM alerts_log WHERE suppressed=0 AND acknowledged=1").fetchone()[0]
            by_asset = {
                r["asset"]: r["c"]
                for r in self.conn.execute("SELECT asset, COUNT(*) c FROM alerts_log WHERE suppressed=0 GROUP BY asset").fetchall()
            }
            by_tf = {
                r["timeframe"]: r["c"]
                for r in self.conn.execute("SELECT timeframe, COUNT(*) c FROM alerts_log WHERE suppressed=0 GROUP BY timeframe").fetchall()
            }
        return {
            "total_detected_events": total,
            "notifications_sent": sent,
            "suppressed_events": total - sent,
            "acknowledgment_rate_pct": round(100.0 * acked / sent, 1) if sent else 0.0,
            "alerts_by_asset": by_asset,
            "alerts_by_timeframe": by_tf,
        }

    def add_custom_level(
        self, level_id: str, asset: str, label: str, price: float, upper: Optional[float], lower: Optional[float]
    ) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO custom_levels VALUES (?,?,?,?,?,?,1,1,?)",
                (level_id, asset, label, price, upper, lower, datetime.now(timezone.utc).isoformat()),
            )
            self.conn.commit()

    def list_custom_levels(self, asset: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            if asset:
                rows = self.conn.execute(
                    "SELECT * FROM custom_levels WHERE asset=? ORDER BY created_at_utc DESC", (asset,)
                ).fetchall()
            else:
                rows = self.conn.execute("SELECT * FROM custom_levels ORDER BY created_at_utc DESC").fetchall()
        return [dict(r) for r in rows]

    def add_journal_entry(
        self, alert_id: Optional[str], asset: str, checklist: Dict[str, bool], decision: str, notes: str, outcome_r: Optional[float]
    ) -> int:
        with self._lock:
            cur = self.conn.execute(
                "INSERT INTO discretionary_journal (alert_id, asset, time_utc, checklist_json, decision, notes, outcome_r) VALUES (?,?,?,?,?,?,?)",
                (alert_id, asset, datetime.now(timezone.utc).isoformat(), json.dumps(checklist), decision, notes, outcome_r),
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def list_journal(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM discretionary_journal ORDER BY entry_id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["checklist"] = json.loads(d.pop("checklist_json", "{}"))
            out.append(d)
        return out

    def set_kv(self, key: str, value: Any) -> None:
        val_str = json.dumps(value) if not isinstance(value, str) else value
        with self._lock:
            self.conn.execute(
                "INSERT INTO kv_state VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at_utc=excluded.updated_at_utc",
                (key, val_str, datetime.now(timezone.utc).isoformat()),
            )
            self.conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.conn.execute("SELECT value FROM kv_state WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]