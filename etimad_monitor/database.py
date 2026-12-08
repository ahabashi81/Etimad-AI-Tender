"""SQLite storage: tenders, tender_details, attachments, monitoring_logs, runs."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from etimad_monitor.models import MatchResult, Tender
from etimad_monitor.normalize import normalize_text

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenders (
    tender_id          TEXT PRIMARY KEY,
    tender_id_string   TEXT,
    tender_name        TEXT,
    tender_name_norm   TEXT,
    reference_number   TEXT,
    agency             TEXT,
    branch_name        TEXT,
    status_id          TEXT,
    publish_date       TEXT,
    last_offer_date    TEXT,
    activity           TEXT,
    tender_type        TEXT,
    booklet_price      TEXT,
    last_enquiries_date TEXT,
    is_ugr             INTEGER DEFAULT 0,
    external_url       TEXT,
    matched            INTEGER DEFAULT 0,
    match_score        REAL DEFAULT 0,
    matched_keywords   TEXT,
    match_stage        TEXT,
    selected_by        TEXT,
    selected_query     TEXT,
    category           TEXT,
    recommendation     TEXT,
    needs_manual_review INTEGER DEFAULT 0,
    details_fetched_at TEXT,
    raw_listing_json   TEXT,
    first_seen         TEXT NOT NULL,
    last_seen          TEXT NOT NULL,
    last_updated       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tenders_name_norm ON tenders(tender_name_norm);
CREATE INDEX IF NOT EXISTS idx_tenders_matched ON tenders(matched);

CREATE TABLE IF NOT EXISTS tender_details (
    tender_id    TEXT NOT NULL,
    tender_name  TEXT,
    component    TEXT NOT NULL,
    status_code  INTEGER,
    html         TEXT,
    text         TEXT,
    fetched_at   TEXT NOT NULL,
    PRIMARY KEY (tender_id, component)
);

CREATE TABLE IF NOT EXISTS attachments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tender_id     TEXT NOT NULL,
    tender_name   TEXT,
    filename      TEXT NOT NULL,
    url           TEXT,
    local_path    TEXT,
    sha256        TEXT,
    content_type  TEXT,
    size_bytes    INTEGER,
    status        TEXT NOT NULL,
    error         TEXT,
    downloaded_at TEXT,
    UNIQUE (tender_id, filename)
);

CREATE TABLE IF NOT EXISTS monitoring_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    ts          TEXT NOT NULL,
    level       TEXT NOT NULL,
    stage       TEXT,
    tender_id   TEXT,
    tender_name TEXT,
    message     TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    run_id            TEXT PRIMARY KEY,
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    status            TEXT,
    mode              TEXT,
    target            TEXT,
    pages_fetched     INTEGER DEFAULT 0,
    tenders_seen      INTEGER DEFAULT 0,
    tenders_selected  INTEGER DEFAULT 0,
    details_fetched   INTEGER DEFAULT 0,
    downloads         INTEGER DEFAULT 0,
    requests          INTEGER DEFAULT 0,
    error             TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Database:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

    # Columns added after the first release; ALTER existing databases in place.
    _ADDED_COLUMNS = {
        "tenders": {"tender_type": "TEXT", "booklet_price": "TEXT", "last_enquiries_date": "TEXT",
                    "selected_query": "TEXT", "saved_at": "TEXT",
                    "full_name": "TEXT", "purpose": "TEXT"},
    }

    def _migrate(self) -> None:
        for table, cols in self._ADDED_COLUMNS.items():
            existing = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for col, ctype in cols.items():
                if col not in existing:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ctype}")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_tenders_deadline ON tenders(last_offer_date)")
        # Parsed public details page (purpose, guarantees...) cached per tender, also for unsaved tenders.
        self.conn.execute("""CREATE TABLE IF NOT EXISTS visitor_details (
            tender_id TEXT PRIMARY KEY, data TEXT NOT NULL, fetched_at TEXT NOT NULL)""")

    def close(self) -> None:
        self.conn.close()

    # --------------------------------------------------------------- tenders
    def get_tender(self, tender_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM tenders WHERE tender_id = ?", (tender_id,)).fetchone()

    def upsert_listing(self, tender: Tender) -> str:
        """Insert/refresh a tender seen in the listing. Returns new | changed | unchanged."""
        now = utcnow()
        existing = self.get_tender(tender.tender_id)
        values = dict(
            tender_id=tender.tender_id,
            tender_id_string=tender.tender_id_string,
            tender_name=tender.tender_name,
            tender_name_norm=normalize_text(tender.tender_name) or None,
            reference_number=tender.reference_number,
            agency=tender.agency,
            branch_name=tender.branch_name,
            status_id=tender.status_id,
            publish_date=tender.publish_date,
            last_offer_date=tender.last_offer_date,
            activity=tender.activity,
            tender_type=tender.tender_type,
            booklet_price=tender.booklet_price,
            last_enquiries_date=tender.last_enquiries_date,
            is_ugr=int(tender.is_ugr),
            external_url=tender.external_url,
            raw_listing_json=json.dumps(tender.raw, ensure_ascii=False) if tender.raw else None,
        )
        if existing is None:
            cols = list(values) + ["first_seen", "last_seen", "last_updated"]
            self.conn.execute(
                f"INSERT INTO tenders ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [*values.values(), now, now, now],
            )
            self.conn.commit()
            return "new"
        changed = existing["status_id"] != tender.status_id or (
            tender.tender_name and existing["tender_name"] != tender.tender_name
        )
        assignments = ", ".join(f"{k} = COALESCE(?, {k})" for k in values if k != "tender_id")
        params = [v for k, v in values.items() if k != "tender_id"]
        self.conn.execute(
            f"UPDATE tenders SET {assignments}, last_seen = ?"
            + (", last_updated = ?" if changed else "")
            + " WHERE tender_id = ?",
            [*params, now, *([now] if changed else []), tender.tender_id],
        )
        self.conn.commit()
        return "changed" if changed else "unchanged"

    def set_selection(
        self,
        tender: Tender,
        *,
        match: MatchResult,
        match_stage: str,
        selected_by: str | None,
        selected_query: str | None = None,
        category: str | None = None,
        recommendation: str | None = None,
        needs_manual_review: bool = False,
    ) -> None:
        hits = [h.__dict__ for h in match.hits]
        self.conn.execute(
            """UPDATE tenders SET matched = ?, match_score = ?, matched_keywords = ?, match_stage = ?,
                   selected_by = COALESCE(?, selected_by), selected_query = COALESCE(?, selected_query), category = ?, recommendation = ?, needs_manual_review = ?,
                   tender_name = COALESCE(?, tender_name), tender_name_norm = COALESCE(?, tender_name_norm),
                   last_updated = ?
               WHERE tender_id = ?""",
            (
                int(match.matched),
                match.score,
                json.dumps(hits, ensure_ascii=False),
                match_stage,
                selected_by,
                normalize_text(selected_query) or None,
                category,
                recommendation,
                int(needs_manual_review),
                tender.tender_name,
                normalize_text(tender.tender_name) or None,
                utcnow(),
                tender.tender_id,
            ),
        )
        self.conn.commit()

    def mark_details_fetched(self, tender_id: str) -> None:
        self.conn.execute("UPDATE tenders SET details_fetched_at = ? WHERE tender_id = ?", (utcnow(), tender_id))
        self.conn.commit()

    def set_summary(self, tender_id: str, name: str | None, purpose: str | None) -> None:
        """Full name and «الغرض من المنافسة» from the public details page."""
        self.conn.execute("UPDATE tenders SET full_name = COALESCE(?, full_name), purpose = COALESCE(?, purpose) "
                          "WHERE tender_id = ?", (name or None, purpose or None, tender_id))
        self.conn.commit()

    def get_visitor_details(self, tender_ids: Iterable[str], max_age_hours: float = 24) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(str(t) for t in tender_ids))
        if not ids:
            return {}
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        out = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows = self.conn.execute(
                f"SELECT tender_id, data FROM visitor_details WHERE fetched_at >= ? AND tender_id IN "
                f"({','.join('?' * len(chunk))})", [cutoff, *chunk])
            for r in rows:
                try:
                    out[r["tender_id"]] = json.loads(r["data"])
                except ValueError:
                    pass
        return out

    def put_visitor_details(self, tender_id: str, data: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO visitor_details (tender_id, data, fetched_at) VALUES (?, ?, ?) "
            "ON CONFLICT(tender_id) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at",
            (str(tender_id), json.dumps(data, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))
        self.conn.commit()

    # ----------------------------------------------------------------- saved
    def mark_saved(self, tender_ids: Iterable[str]) -> None:
        """Tenders the user picked from a live Etimad search (shown under «المحفوظة»)."""
        now = utcnow()
        self.conn.executemany("UPDATE tenders SET saved_at = COALESCE(saved_at, ?) WHERE tender_id = ?",
                              [(now, tid) for tid in tender_ids])
        self.conn.commit()

    def unsave(self, tender_id: str) -> bool:
        cur = self.conn.execute("UPDATE tenders SET saved_at = NULL WHERE tender_id = ? AND saved_at IS NOT NULL",
                                (tender_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def saved_ids(self, tender_ids: Iterable[str]) -> set[str]:
        ids = [str(t) for t in tender_ids]
        if not ids:
            return set()
        rows = self.conn.execute(
            f"SELECT tender_id FROM tenders WHERE saved_at IS NOT NULL AND tender_id IN ({', '.join('?' for _ in ids)})",
            ids)
        return {r["tender_id"] for r in rows}

    def find_tenders_by_name(self, name: str, mode: str = "contains") -> list[sqlite3.Row]:
        norm = normalize_text(name)
        # Also return tenders that an earlier --tender-name run selected (e.g. matched via detail text).
        if mode == "exact":
            sql, arg = "SELECT * FROM tenders WHERE tender_name_norm = ? OR selected_query = ?", norm
        else:
            sql = "SELECT * FROM tenders WHERE tender_name_norm LIKE ? ESCAPE '\\' OR selected_query = ?"
            arg = "%" + _escape_like(norm) + "%"
        return list(self.conn.execute(sql + " ORDER BY last_seen DESC", (arg, norm)))

    def list_tenders(self, *, matched_only: bool = False, tender_ids: Iterable[str] | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM tenders"
        clauses, args = [], []
        if matched_only:
            clauses.append("(matched = 1 OR selected_by IS NOT NULL)")
        if tender_ids is not None:
            ids = list(tender_ids)
            if not ids:
                return []
            clauses.append(f"tender_id IN ({', '.join('?' for _ in ids)})")
            args.extend(ids)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        return list(self.conn.execute(sql + " ORDER BY last_seen DESC", args))

    # ---------------------------------------------------------------- browse
    BROWSE_SORTS = {
        "deadline": "CASE WHEN last_offer_date IS NULL THEN 1 ELSE 0 END, last_offer_date ASC",
        "published": "publish_date DESC",
        "score": "match_score DESC, last_offer_date ASC",
        "seen": "last_seen DESC",
        "saved": "saved_at DESC",
    }

    def browse(
        self,
        *,
        q: str | None = None,
        agency: str | None = None,
        activity: str | None = None,
        tender_type: str | None = None,
        deadline_from: str | None = None,
        deadline_to: str | None = None,
        open_only: bool = False,
        matched_only: bool = False,
        saved_only: bool = False,
        now: str | None = None,
        sort: str = "deadline",
        page: int = 1,
        page_size: int = 24,
    ) -> tuple[list[sqlite3.Row], int]:
        """Filtered, paged view over stored tenders (for the browse page)."""
        clauses, args = [], []
        if q and q.strip():
            norm = "%" + _escape_like(normalize_text(q)) + "%"
            raw = "%" + _escape_like(q.strip()) + "%"
            clauses.append("(tender_name_norm LIKE ? ESCAPE '\\' OR agency LIKE ? ESCAPE '\\' "
                           "OR reference_number LIKE ? ESCAPE '\\' OR activity LIKE ? ESCAPE '\\' "
                           "OR full_name LIKE ? ESCAPE '\\' OR purpose LIKE ? ESCAPE '\\')")
            args += [norm, raw, raw, raw, raw, raw]
        for col, value in (("agency", agency), ("activity", activity), ("tender_type", tender_type)):
            if value:
                clauses.append(f"{col} = ?")
                args.append(value)
        if deadline_from:
            clauses.append("substr(last_offer_date, 1, 10) >= ?")
            args.append(deadline_from[:10])
        if deadline_to:
            clauses.append("substr(last_offer_date, 1, 10) <= ?")
            args.append(deadline_to[:10])
        if open_only:
            clauses.append("last_offer_date >= ?")
            args.append(now or datetime.now().replace(microsecond=0).isoformat())
        if matched_only:
            clauses.append("matched = 1")
        if saved_only:
            clauses.append("saved_at IS NOT NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        total = self.conn.execute(f"SELECT COUNT(*) FROM tenders{where}", args).fetchone()[0]
        order = self.BROWSE_SORTS.get(sort, self.BROWSE_SORTS["deadline"])
        page_size = max(1, min(int(page_size), 200))
        offset = (max(1, int(page)) - 1) * page_size
        rows = list(self.conn.execute(
            f"SELECT * FROM tenders{where} ORDER BY {order} LIMIT ? OFFSET ?", [*args, page_size, offset]
        ))
        return rows, total

    def facets(self, saved_only: bool = False) -> dict[str, list[dict[str, Any]]]:
        out = {}
        extra = " AND saved_at IS NOT NULL" if saved_only else ""
        for col in ("agency", "activity", "tender_type"):
            rows = self.conn.execute(
                f"SELECT {col} AS value, COUNT(*) AS n FROM tenders WHERE {col} IS NOT NULL AND {col} != ''{extra} "
                f"GROUP BY {col} ORDER BY n DESC, {col} LIMIT 300"
            )
            out[col] = [{"value": r["value"], "count": r["n"]} for r in rows]
        return out

    # --------------------------------------------------------------- details
    def save_detail(self, tender: Tender, component: str, status_code: int, html: str, text: str) -> None:
        self.conn.execute(
            """INSERT INTO tender_details (tender_id, tender_name, component, status_code, html, text, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(tender_id, component) DO UPDATE SET
                   tender_name = excluded.tender_name, status_code = excluded.status_code,
                   html = excluded.html, text = excluded.text, fetched_at = excluded.fetched_at""",
            (tender.tender_id, tender.tender_name, component, status_code, html, text, utcnow()),
        )
        self.conn.commit()

    def get_details(self, tender_id: str) -> dict[str, str]:
        rows = self.conn.execute("SELECT component, text FROM tender_details WHERE tender_id = ?", (tender_id,))
        return {r["component"]: r["text"] or "" for r in rows}

    def get_detail_html(self, tender_id: str, component: str) -> str | None:
        row = self.conn.execute(
            "SELECT html FROM tender_details WHERE tender_id = ? AND component = ?", (tender_id, component)
        ).fetchone()
        return row["html"] if row else None

    # ----------------------------------------------------------- attachments
    def get_attachment(self, tender_id: str, filename: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM attachments WHERE tender_id = ? AND filename = ?", (tender_id, filename)
        ).fetchone()

    def save_attachment(self, **fields: Any) -> None:
        fields.setdefault("downloaded_at", utcnow())
        cols = list(fields)
        updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("tender_id", "filename"))
        self.conn.execute(
            f"INSERT INTO attachments ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
            f"ON CONFLICT(tender_id, filename) DO UPDATE SET {updates}",
            list(fields.values()),
        )
        self.conn.commit()

    def list_attachments(self, tender_ids: Iterable[str] | None = None) -> list[sqlite3.Row]:
        if tender_ids is None:
            return list(self.conn.execute("SELECT * FROM attachments ORDER BY tender_id, filename"))
        ids = list(tender_ids)
        if not ids:
            return []
        return list(
            self.conn.execute(
                f"SELECT * FROM attachments WHERE tender_id IN ({', '.join('?' for _ in ids)}) ORDER BY tender_id, filename",
                ids,
            )
        )

    # ------------------------------------------------------------ logs/runs
    def log(self, *, run_id: str | None, level: str, stage: str | None, message: str,
            tender_id: str | None = None, tender_name: str | None = None) -> None:
        self.conn.execute(
            "INSERT INTO monitoring_logs (run_id, ts, level, stage, tender_id, tender_name, message) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run_id, utcnow(), level, stage, tender_id, tender_name, message),
        )
        self.conn.commit()

    def start_run(self, run_id: str, mode: str, target: str | None) -> None:
        self.conn.execute(
            "INSERT INTO runs (run_id, started_at, status, mode, target) VALUES (?, ?, 'running', ?, ?)",
            (run_id, utcnow(), mode, target),
        )
        self.conn.commit()

    def finish_run(self, run_id: str, status: str, error: str | None = None, **counters: int) -> None:
        sets = ", ".join(f"{k} = ?" for k in counters)
        self.conn.execute(
            f"UPDATE runs SET finished_at = ?, status = ?, error = ?{', ' + sets if sets else ''} WHERE run_id = ?",
            [utcnow(), status, error, *counters.values(), run_id],
        )
        self.conn.commit()


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
