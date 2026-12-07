from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import SQLITE_DB_PATH


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_fingerprint(url: str = "", title: str = "") -> str:
    base = (url or "").strip().lower().rstrip("/")
    if not base:
        base = "title:" + "".join((title or "").strip().lower().split())
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:24]


class IntelDB:
    def __init__(self, db_path: str = SQLITE_DB_PATH) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS intel_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    body_md TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'ai_dev',
                    source_origin TEXT NOT NULL DEFAULT 'rss_official',
                    source_name TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    credibility_badge TEXT NOT NULL DEFAULT '多源交叉印证',
                    score REAL NOT NULL DEFAULT 7.5,
                    sentiment TEXT NOT NULL DEFAULT 'neutral',
                    validity_window TEXT NOT NULL DEFAULT '24h',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    metrics_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'published',
                    pinned INTEGER NOT NULL DEFAULT 0,
                    published_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_intel_status_cat_time
                    ON intel_items(status, category, pinned DESC, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_intel_score
                    ON intel_items(score DESC, created_at DESC);

                CREATE TABLE IF NOT EXISTS kols (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    handle TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    platform TEXT NOT NULL DEFAULT 'X',
                    track TEXT NOT NULL DEFAULT 'AI极客',
                    followers TEXT NOT NULL DEFAULT '',
                    quality_note TEXT NOT NULL DEFAULT '',
                    highlight_reason TEXT NOT NULL DEFAULT '',
                    profile_url TEXT NOT NULL DEFAULT '',
                    featured_url TEXT NOT NULL DEFAULT '',
                    score REAL NOT NULL DEFAULT 8.0,
                    status TEXT NOT NULL DEFAULT 'published',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS market_pulse (
                    key TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    value TEXT NOT NULL,
                    change TEXT NOT NULL DEFAULT '',
                    direction TEXT NOT NULL DEFAULT 'neutral',
                    source TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 50,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS raw_ingests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_origin TEXT NOT NULL,
                    source_label TEXT NOT NULL DEFAULT '',
                    raw_preview TEXT NOT NULL DEFAULT '',
                    items_created INTEGER NOT NULL DEFAULT 0,
                    kols_created INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ok',
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_top5 (
                    pick_date TEXT NOT NULL,
                    rank INTEGER NOT NULL,
                    intel_id INTEGER NOT NULL,
                    editor_reason TEXT NOT NULL DEFAULT '',
                    headline_angle TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (pick_date, rank)
                );
                """
            )
            defaults = {
                "auto_publish": "true",
                "min_publish_score": "6.5",
                "macro_sentiment_score": "52",
                "macro_sentiment_label": "理性分歧",
                "macro_sentiment_note": "等待最新双源宏观与盘面数据更新",
                "last_auto_run": "",
            }
            now = utc_now_iso()
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

    def get_settings(self) -> dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(value), utc_now_iso()),
            )

    def has_fingerprint(self, fp: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM intel_items WHERE fingerprint = ? LIMIT 1", (fp,)
            ).fetchone()
            return row is not None

    def upsert_intel_item(self, item: dict[str, Any]) -> tuple[int, bool]:
        fp = item.get("fingerprint") or make_fingerprint(
            item.get("source_url", ""), item.get("title", "")
        )
        now = utc_now_iso()
        tags_json = json.dumps(item.get("tags") or [], ensure_ascii=False)
        metrics_json = json.dumps(item.get("metrics") or {}, ensure_ascii=False)
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT id FROM intel_items WHERE fingerprint = ?", (fp,)
            ).fetchone()
            if existing:
                return int(existing["id"]), False
            cur = conn.execute(
                """
                INSERT INTO intel_items (
                    fingerprint, title, summary, body_md, category, source_origin,
                    source_name, source_url, credibility_badge, score, sentiment,
                    validity_window, tags_json, metrics_json, status, pinned,
                    published_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fp,
                    str(item.get("title", "")).strip()[:220],
                    str(item.get("summary", "")).strip()[:600],
                    str(item.get("body_md", "")).strip(),
                    item.get("category", "ai_dev"),
                    item.get("source_origin", "rss_official"),
                    str(item.get("source_name", "")).strip()[:80],
                    str(item.get("source_url", "")).strip()[:500],
                    item.get("credibility_badge", "多源交叉印证"),
                    float(item.get("score", 7.5)),
                    item.get("sentiment", "neutral"),
                    item.get("validity_window", "24h"),
                    tags_json,
                    metrics_json,
                    item.get("status", "published"),
                    int(item.get("pinned", 0)),
                    item.get("published_at") or now,
                    now,
                ),
            )
            return int(cur.lastrowid), True

    @staticmethod
    def _row_to_intel(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["tags"] = json.loads(d.pop("tags_json", "[]"))
        except Exception:
            d["tags"] = []
        try:
            d["metrics"] = json.loads(d.pop("metrics_json", "{}"))
        except Exception:
            d["metrics"] = {}
        return d

    def list_intel(
        self,
        *,
        status: str | None = "published",
        category: str | None = None,
        source_origin: str | None = None,
        badge: str | None = None,
        q: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if category and category != "all":
            clauses.append("category = ?")
            params.append(category)
        if source_origin and source_origin != "all":
            clauses.append("source_origin = ?")
            params.append(source_origin)
        if badge and badge != "all":
            clauses.append("credibility_badge = ?")
            params.append(badge)
        if q:
            like = f"%{q.strip()}%"
            clauses.append(
                "(title LIKE ? OR summary LIKE ? OR body_md LIKE ? OR tags_json LIKE ? OR source_name LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
            SELECT * FROM intel_items
            {where}
            ORDER BY pinned DESC, created_at DESC, score DESC
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        with self._conn() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._row_to_intel(r) for r in rows]

    def get_intel(self, item_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM intel_items WHERE id = ?", (item_id,)).fetchone()
            return self._row_to_intel(row) if row else None

    def update_intel(self, item_id: int, updates: dict[str, Any]) -> bool:
        allowed = {
            "title", "summary", "body_md", "category", "credibility_badge",
            "score", "sentiment", "validity_window", "status", "pinned",
        }
        sets = []
        params: list[Any] = []
        for k, v in updates.items():
            if k in allowed:
                sets.append(f"{k} = ?")
                params.append(v)
        if not sets:
            return False
        params.append(item_id)
        with self._conn() as conn:
            cur = conn.execute(f"UPDATE intel_items SET {', '.join(sets)} WHERE id = ?", params)
            return cur.rowcount > 0

    def delete_intel(self, item_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM intel_items WHERE id = ?", (item_id,))
            return cur.rowcount > 0

    def upsert_kol(self, kol: dict[str, Any]) -> bool:
        handle = str(kol.get("handle", "")).strip()
        if not handle:
            return False
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO kols (
                    handle, name, platform, track, followers, quality_note,
                    highlight_reason, profile_url, featured_url, score, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(handle) DO UPDATE SET
                    name=excluded.name,
                    platform=excluded.platform,
                    track=excluded.track,
                    followers=CASE WHEN excluded.followers != '' THEN excluded.followers ELSE kols.followers END,
                    quality_note=CASE WHEN excluded.quality_note != '' THEN excluded.quality_note ELSE kols.quality_note END,
                    highlight_reason=CASE WHEN excluded.highlight_reason != '' THEN excluded.highlight_reason ELSE kols.highlight_reason END,
                    profile_url=CASE WHEN excluded.profile_url != '' THEN excluded.profile_url ELSE kols.profile_url END,
                    featured_url=CASE WHEN excluded.featured_url != '' THEN excluded.featured_url ELSE kols.featured_url END,
                    score=excluded.score,
                    updated_at=excluded.updated_at
                """,
                (
                    handle,
                    str(kol.get("name") or handle).strip()[:120],
                    kol.get("platform", "X"),
                    kol.get("track", "AI极客"),
                    str(kol.get("followers", "")).strip()[:40],
                    str(kol.get("quality_note", "")).strip()[:400],
                    str(kol.get("highlight_reason", "")).strip()[:400],
                    str(kol.get("profile_url", "")).strip()[:300],
                    str(kol.get("featured_url", "")).strip()[:300],
                    float(kol.get("score", 8.0)),
                    kol.get("status", "published"),
                    now,
                ),
            )
            return True

    def list_kols(self, *, track: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        clauses = ["status = 'published'"]
        params: list[Any] = []
        if track and track != "all":
            clauses.append("track = ?")
            params.append(track)
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM kols WHERE {' AND '.join(clauses)} ORDER BY score DESC, updated_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_kol(self, kol_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM kols WHERE id = ?", (kol_id,))
            return cur.rowcount > 0

    def upsert_pulse(self, items: list[dict[str, Any]]) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            for p in items:
                conn.execute(
                    """
                    INSERT INTO market_pulse (key, label, value, change, direction, source, url, sort_order, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        label=excluded.label,
                        value=excluded.value,
                        change=excluded.change,
                        direction=excluded.direction,
                        source=excluded.source,
                        url=excluded.url,
                        sort_order=excluded.sort_order,
                        updated_at=excluded.updated_at
                    """,
                    (
                        p["key"],
                        p["label"],
                        p["value"],
                        p.get("change", ""),
                        p.get("direction", "neutral"),
                        p.get("source", ""),
                        p.get("url", ""),
                        int(p.get("sort_order", 50)),
                        now,
                    ),
                )

    def list_pulse(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM market_pulse ORDER BY sort_order ASC, key ASC").fetchall()
            return [dict(r) for r in rows]

    def log_ingest(
        self,
        *,
        source_origin: str,
        source_label: str,
        raw_preview: str,
        items_created: int,
        kols_created: int,
        status: str = "ok",
        error: str = "",
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO raw_ingests (source_origin, source_label, raw_preview, items_created, kols_created, status, error, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (source_origin, source_label, raw_preview[:500], items_created, kols_created, status, error[:500], utc_now_iso()),
            )

    def list_ingests(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM raw_ingests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def save_daily_top5(self, pick_date: str, picks: list[dict[str, Any]]) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute("DELETE FROM daily_top5 WHERE pick_date = ?", (pick_date,))
            for rank, p in enumerate(picks[:5], 1):
                conn.execute(
                    """
                    INSERT INTO daily_top5 (pick_date, rank, intel_id, editor_reason, headline_angle, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pick_date,
                        rank,
                        int(p["intel_id"]),
                        str(p.get("editor_reason") or "").strip()[:240],
                        str(p.get("headline_angle") or "").strip()[:40],
                        now,
                    ),
                )

    def get_daily_top5(self, pick_date: str | None = None) -> dict[str, Any]:
        with self._conn() as conn:
            target_date = pick_date
            if not target_date:
                row = conn.execute("SELECT MAX(pick_date) as d FROM daily_top5").fetchone()
                target_date = row["d"] if row and row["d"] else ""
            if not target_date:
                return {"pick_date": "", "items": []}
            rows = conn.execute(
                """
                SELECT t.pick_date, t.rank, t.editor_reason, t.headline_angle, i.*
                FROM daily_top5 t
                JOIN intel_items i ON i.id = t.intel_id
                WHERE t.pick_date = ? AND i.status = 'published'
                ORDER BY t.rank ASC
                """,
                (target_date,),
            ).fetchall()
            return {"pick_date": target_date, "items": [self._row_to_intel(r) for r in rows]}

    def list_top5_dates(self, limit: int = 14) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT pick_date FROM daily_top5 ORDER BY pick_date DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [r["pick_date"] for r in rows]

    def get_stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            total_pub = conn.execute("SELECT COUNT(*) FROM intel_items WHERE status='published'").fetchone()[0]
            total_draft = conn.execute("SELECT COUNT(*) FROM intel_items WHERE status='draft'").fetchone()[0]
            high_score = conn.execute("SELECT COUNT(*) FROM intel_items WHERE status='published' AND score >= 8.0").fetchone()[0]
            deals_cnt = conn.execute("SELECT COUNT(*) FROM intel_items WHERE status='published' AND category='deals'").fetchone()[0]
            deep_cnt = conn.execute("SELECT COUNT(*) FROM intel_items WHERE status='published' AND category='deep_report'").fetchone()[0]
            kol_cnt = conn.execute("SELECT COUNT(*) FROM kols WHERE status='published'").fetchone()[0]
            by_cat = {
                r["category"]: r["c"]
                for r in conn.execute("SELECT category, COUNT(*) as c FROM intel_items WHERE status='published' GROUP BY category").fetchall()
            }
            by_src = {
                r["source_origin"]: r["c"]
                for r in conn.execute("SELECT source_origin, COUNT(*) as c FROM intel_items WHERE status='published' GROUP BY source_origin").fetchall()
            }
            return {
                "total_published": total_pub,
                "total_draft": total_draft,
                "high_score_count": high_score,
                "deals_count": deals_cnt,
                "deep_report_count": deep_cnt,
                "kol_count": kol_cnt,
                "by_category": by_cat,
                "by_source": by_src,
            }
