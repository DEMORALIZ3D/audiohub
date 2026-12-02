import asyncio
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil

from ..config import settings

logger = logging.getLogger(__name__)
_PROCESS_START_TIME = time.time()


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 1)
    idx = (len(sorted_vals) - 1) * pct
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    val = sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac
    return round(val, 1)


def _categorize_route(path: str) -> str:
    if path.startswith("/api/v1/discovery"):
        return "home"
    if path.startswith("/api/v1/search"):
        return "search"
    if path.startswith("/api/v1/stream") or path.startswith("/rest/stream"):
        return "stream"
    if path.startswith("/api/v1/uploads"):
        return "uploads"
    if path.startswith("/api/v1/connect"):
        return "connect"
    if path.startswith("/api/v1/artists"):
        return "artists"
    if path.startswith("/api/v1/albums"):
        return "albums"
    return "other"


class TelemetryService:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or (settings.DATA_DIR / "telemetry.db")
        self._lock = threading.Lock()
        self._write_count = 0
        self._initialized = False

    def set_db_path(self, new_path: Path) -> None:
        with self._lock:
            self.db_path = new_path
            self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        if not self._initialized:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS request_metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    method TEXT NOT NULL,
                    route TEXT NOT NULL,
                    category TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    duration_ms REAL NOT NULL,
                    user_id TEXT,
                    error_type TEXT,
                    error_msg TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_req_ts ON request_metrics(ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_req_cat ON request_metrics(category, ts)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS playback_telemetry (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    user_id TEXT,
                    username TEXT,
                    device_name TEXT,
                    network_type TEXT,
                    track_id TEXT,
                    is_uploaded INTEGER DEFAULT 0,
                    event_type TEXT NOT NULL,
                    level TEXT NOT NULL,
                    duration_ms REAL DEFAULT 0,
                    details TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pb_ts ON playback_telemetry(ts)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pb_user ON playback_telemetry(user_id, ts)")
            conn.commit()
            self._initialized = True
        return conn

    def _maybe_prune_locked(self, conn: sqlite3.Connection) -> None:
        self._write_count += 1
        if self._write_count % 400 == 0:
            cutoff = time.time() - (14 * 86400)
            conn.execute("DELETE FROM request_metrics WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM playback_telemetry WHERE ts < ?", (cutoff,))

    def record_request_sync(
        self,
        method: str,
        route: str,
        status_code: int,
        duration_ms: float,
        user_id: Optional[str] = None,
        error_type: Optional[str] = None,
        error_msg: Optional[str] = None,
    ) -> None:
        category = _categorize_route(route)
        with self._lock:
            try:
                conn = self._connect()
                try:
                    conn.execute(
                        """
                        INSERT INTO request_metrics
                        (ts, method, route, category, status_code, duration_ms, user_id, error_type, error_msg)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            time.time(),
                            method[:12],
                            route[:255],
                            category,
                            int(status_code),
                            round(float(duration_ms), 2),
                            user_id[:64] if user_id else None,
                            error_type[:80] if error_type else None,
                            error_msg[:500] if error_msg else None,
                        ),
                    )
                    self._maybe_prune_locked(conn)
                    conn.commit()
                finally:
                    conn.close()
            except Exception as e:
                logger.debug(f"Telemetry request write skipped: {e}")

    async def record_request(self, **kwargs) -> None:
        await asyncio.to_thread(self.record_request_sync, **kwargs)

    def record_playback_events_sync(self, events: List[Dict[str, Any]]) -> int:
        if not events:
            return 0
        now = time.time()
        rows = []
        for ev in events[:50]:
            rows.append(
                (
                    float(ev.get("ts") or now),
                    (ev.get("user_id") or "")[:64] or None,
                    (ev.get("username") or "")[:64] or None,
                    (ev.get("device_name") or "")[:80] or None,
                    (ev.get("network_type") or "unknown")[:32],
                    (ev.get("track_id") or "")[:80] or None,
                    1 if ev.get("is_uploaded") else 0,
                    (ev.get("event_type") or "info")[:32],
                    (ev.get("level") or "info")[:16],
                    float(ev.get("duration_ms") or 0.0),
                    str(ev.get("details") or "")[:600],
                )
            )
        with self._lock:
            try:
                conn = self._connect()
                try:
                    conn.executemany(
                        """
                        INSERT INTO playback_telemetry
                        (ts, user_id, username, device_name, network_type, track_id, is_uploaded, event_type, level, duration_ms, details)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                    self._maybe_prune_locked(conn)
                    conn.commit()
                    return len(rows)
                finally:
                    conn.close()
            except Exception as e:
                logger.debug(f"Telemetry playback write skipped: {e}")
                return 0

    def get_summary(self, window_hours: int = 24, user_names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        cutoff = time.time() - (max(1, window_hours) * 3600)
        user_names = user_names or {}

        with self._lock:
            conn = self._connect()
            try:
                req_rows = conn.execute(
                    "SELECT category, status_code, duration_ms FROM request_metrics WHERE ts >= ?",
                    (cutoff,),
                ).fetchall()
                pb_rows = conn.execute(
                    "SELECT user_id, username, is_uploaded, event_type, level FROM playback_telemetry WHERE ts >= ?",
                    (cutoff,),
                ).fetchall()
            finally:
                conn.close()

        # Latency stats by endpoint category
        by_cat: Dict[str, List[float]] = {}
        total_requests = 0
        error_4xx = 0
        error_5xx = 0

        for r in req_rows:
            total_requests += 1
            cat = r["category"]
            by_cat.setdefault(cat, []).append(float(r["duration_ms"]))
            sc = int(r["status_code"])
            if 400 <= sc < 500:
                error_4xx += 1
            elif sc >= 500:
                error_5xx += 1

        latencies = []
        for cat in ["home", "search", "stream", "uploads", "artists", "albums", "connect", "other"]:
            vals = sorted(by_cat.get(cat, []))
            if not vals and cat not in ("home", "search", "stream", "uploads"):
                continue
            latencies.append(
                {
                    "category": cat,
                    "count": len(vals),
                    "p50_ms": _percentile(vals, 0.50),
                    "p95_ms": _percentile(vals, 0.95),
                    "max_ms": round(max(vals), 1) if vals else 0.0,
                }
            )

        # Playback reliability & per-user breakdown
        pb_totals = {"total": 0, "cache_hit": 0, "stall": 0, "retry": 0, "error": 0, "uploaded_issues": 0}
        per_user: Dict[str, Dict[str, Any]] = {}

        for p in pb_rows:
            pb_totals["total"] += 1
            ev_type = (p["event_type"] or "").lower()
            lvl = (p["level"] or "").lower()
            uid = p["user_id"] or "anonymous"
            uname = p["username"] or user_names.get(uid) or uid

            u_entry = per_user.setdefault(
                uid,
                {
                    "user_id": uid,
                    "username": uname,
                    "cache_hits": 0,
                    "stalls": 0,
                    "retries": 0,
                    "errors": 0,
                    "uploaded_issues": 0,
                },
            )
            if ev_type == "cache_hit":
                pb_totals["cache_hit"] += 1
                u_entry["cache_hits"] += 1
            elif ev_type == "stall":
                pb_totals["stall"] += 1
                u_entry["stalls"] += 1
            elif ev_type == "retry":
                pb_totals["retry"] += 1
                u_entry["retries"] += 1
            elif ev_type == "error" or lvl == "error":
                pb_totals["error"] += 1
                u_entry["errors"] += 1

            if p["is_uploaded"] and ev_type in ("stall", "retry", "error"):
                pb_totals["uploaded_issues"] += 1
                u_entry["uploaded_issues"] += 1

        # System metrics via psutil
        proc = psutil.Process(os.getpid())
        mem_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
        uptime_sec = int(time.time() - _PROCESS_START_TIME)

        return {
            "window_hours": window_hours,
            "system": {
                "uptime_seconds": uptime_sec,
                "memory_mb": mem_mb,
                "memory_limit_mb": 768,
                "cpu_percent": cpu_pct,
                "total_requests": total_requests,
                "error_4xx": error_4xx,
                "error_5xx": error_5xx,
                "error_rate_pct": round((error_5xx / total_requests) * 100, 2) if total_requests else 0.0,
            },
            "latencies": latencies,
            "playback": pb_totals,
            "per_user": sorted(
                per_user.values(),
                key=lambda x: (x["errors"] + x["stalls"] + x["retries"]),
                reverse=True,
            ),
        }

    def get_events(
        self,
        category: Optional[str] = None,
        level: Optional[str] = None,
        user_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 300))
        events: List[Dict[str, Any]] = []

        with self._lock:
            conn = self._connect()
            try:
                if not category or category in ("server", "slow", "http"):
                    req_sql = """
                        SELECT ts, method, route, category, status_code, duration_ms, user_id, error_type, error_msg
                        FROM request_metrics
                        WHERE (status_code >= 400 OR duration_ms >= 1000.0)
                    """
                    req_params: List[Any] = []
                    if user_id:
                        req_sql += " AND user_id = ?"
                        req_params.append(user_id)
                    if level == "error":
                        req_sql += " AND status_code >= 500"
                    elif level == "warn":
                        req_sql += " AND ((status_code >= 400 AND status_code < 500) OR duration_ms >= 1000.0)"
                    req_sql += " ORDER BY ts DESC LIMIT ?"
                    req_params.append(limit)
                    for r in conn.execute(req_sql, req_params).fetchall():
                        sc = int(r["status_code"])
                        lvl = "error" if sc >= 500 else "warn"
                        msg = f"{r['method']} {r['route']} -> HTTP {sc} ({r['duration_ms']}ms)"
                        if r["error_msg"]:
                            msg += f" | {r['error_msg']}"
                        events.append(
                            {
                                "ts": r["ts"],
                                "source": "server",
                                "category": r["category"],
                                "level": lvl,
                                "user_id": r["user_id"],
                                "duration_ms": r["duration_ms"],
                                "message": msg,
                            }
                        )

                if not category or category in ("playback", "stream", "network", "cache", "cast"):
                    pb_sql = """
                        SELECT ts, user_id, username, device_name, network_type, track_id, is_uploaded, event_type, level, duration_ms, details
                        FROM playback_telemetry
                        WHERE 1=1
                    """
                    pb_params: List[Any] = []
                    if user_id:
                        pb_sql += " AND user_id = ?"
                        pb_params.append(user_id)
                    if level:
                        pb_sql += " AND level = ?"
                        pb_params.append(level)
                    if category in ("stream", "network", "cache", "cast"):
                        pb_sql += " AND event_type = ?"
                        pb_params.append(category)
                    pb_sql += " ORDER BY ts DESC LIMIT ?"
                    pb_params.append(limit)
                    for p in conn.execute(pb_sql, pb_params).fetchall():
                        tag = "uploaded" if p["is_uploaded"] else "remote"
                        who = p["username"] or p["user_id"] or "anonymous"
                        msg = f"[{who} • {p['network_type']} • {tag}] {p['event_type']}: {p['details'] or p['track_id'] or ''}"
                        events.append(
                            {
                                "ts": p["ts"],
                                "source": "client",
                                "category": p["event_type"],
                                "level": p["level"],
                                "user_id": p["user_id"],
                                "duration_ms": p["duration_ms"],
                                "message": msg,
                            }
                        )
            finally:
                conn.close()

        events.sort(key=lambda e: e["ts"], reverse=True)
        return events[:limit]

    def clear_all(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM request_metrics")
                conn.execute("DELETE FROM playback_telemetry")
                conn.commit()
            finally:
                conn.close()


telemetry_service = TelemetryService()
