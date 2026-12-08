"""Local web UI (FastAPI). Bind to localhost only: it can start runs with your saved Etimad session."""

from __future__ import annotations

import json
import threading
from urllib.parse import quote
import traceback
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from etimad_monitor.config import Settings, load_keywords, load_settings
from etimad_monitor.database import Database
from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.logging_setup import setup_logging
from etimad_monitor.pipeline import RunOptions
from etimad_monitor.tender_name import TenderTarget

STATIC = Path(__file__).parent / "static"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class Job:
    id: str
    kind: str
    params: dict[str, Any]
    status: str = "running"  # running | done | failed
    started_at: str = field(default_factory=_now)
    finished_at: str | None = None
    start_log_id: int = 0
    result: dict[str, Any] | None = None
    error: str | None = None


class JobManager:
    """Runs one Etimad job at a time in a background thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self.current: Job | None = None
        self.history: list[Job] = []

    def start(self, kind: str, params: dict, start_log_id: int, work: Callable[[], dict]) -> Job:
        with self._lock:
            if self.current and self.current.status == "running":
                raise HTTPException(409, "يوجد تشغيل قيد التنفيذ. انتظر حتى ينتهي.")
            job = Job(id=uuid.uuid4().hex[:10], kind=kind, params=params, start_log_id=start_log_id)
            self.current = job
            self.history.insert(0, job)
            del self.history[20:]

        def target():
            try:
                job.result = work()
                job.status = "done"
            except Exception as exc:  # surfaced in the UI
                job.status, job.error = "failed", f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
            finally:
                job.finished_at = _now()

        threading.Thread(target=target, name=f"job-{job.id}", daemon=True).start()
        return job


class JobRequest(BaseModel):
    kind: str = "run"  # run | discover | sync
    sync_pages: int | None = None
    sync_keywords: bool = True
    tender_name: str | None = None
    tender_id: str | None = None
    name_match: str = "contains"
    fetch_details: bool = True
    download: bool = True
    force: bool = False
    max_pages: int | None = None
    pages: int = 1


class ExportRequest(BaseModel):
    tender_name: str | None = None
    tender_id: str | None = None
    name_match: str = "contains"
    all: bool = False
    format: str = "xlsx"


class KeywordCheck(BaseModel):
    text: str


class LiveSearchRequest(BaseModel):
    filters: dict[str, Any] = {}
    page: int = 1
    page_size: int = 24


class AiScanRequest(BaseModel):
    filters: dict[str, Any] = {}
    refresh: bool = False


class CrmRequest(BaseModel):
    tender_ids: list[str]


class SaveRequest(BaseModel):
    tender_ids: list[str]
    fetch_details: bool = False


def _row(r) -> dict[str, Any]:
    return {k: r[k] for k in r.keys()}


def _tender_page_url(base_url: str, r) -> str | None:
    """Public Etimad page for a tender (works without login)."""
    sid = r["tender_id_string"]
    if not sid:
        return None
    return f"{base_url}/Tender/DetailsForVisitor?STenderId={quote(sid, safe='')}"


def _tender_summary(r, base_url: str = "https://tenders.etimad.sa") -> dict[str, Any]:
    d = _row(r)
    d.pop("raw_listing_json", None)
    d["etimad_url"] = _tender_page_url(base_url, r)
    try:
        d["matched_keywords"] = json.loads(d.get("matched_keywords") or "[]")
    except ValueError:
        d["matched_keywords"] = []
    return d


def create_app(
    config_path: str | None = None,
    keywords_path: str | None = None,
    runner: Callable[[Settings, RunOptions], Any] | None = None,
    discoverer: Callable[[Settings, TenderTarget, int], Path] | None = None,
    live_runner: Callable[[Callable[[Any], Any]], Any] | None = None,
) -> FastAPI:
    settings = load_settings(config_path)
    setup_logging(settings.path("logs_dir"))
    jobs = JobManager()
    app = FastAPI(title="Etimad AI Tender Monitoring", docs_url="/api/docs", openapi_url="/api/openapi.json")

    if runner is None:
        from etimad_monitor.service import run_monitor

        def runner(s, opts):  # noqa: E306
            return run_monitor(s, opts, keywords_path)
    if discoverer is None:
        from etimad_monitor.service import run_discover as discoverer  # type: ignore[assignment]

    if live_runner is None:
        from etimad_monitor.live_search import BrowserWorker

        live_runner = BrowserWorker(settings)
    from etimad_monitor.live_search import LiveSearch, SearchInputError

    live = LiveSearch(settings, live_runner)

    def fresh_settings() -> Settings:
        return load_settings(config_path)  # pick up edits to settings.json without a restart

    def db() -> Database:
        return Database(settings.path("db_path"))

    from etimad_monitor.ai_scan import AiMatcher, AiScanner, Taxonomy, TaxonomyError
    from etimad_monitor.config import DEFAULT_SETTINGS_PATH

    cfg_dir = Path(config_path).parent if config_path else DEFAULT_SETTINGS_PATH.parent
    default_tax = cfg_dir / "ai_taxonomy.json"
    if not default_tax.exists():
        default_tax = DEFAULT_SETTINGS_PATH.parent / "ai_taxonomy.json"
    taxonomy = Taxonomy(default_tax, settings.path("db_path").parent / "ai_taxonomy.json")
    scanner = AiScanner(live, taxonomy, db, settings)
    app.state.scanner = scanner

    def offer_date(t) -> Any:
        return (t.raw or {}).get("offersOpeningDate")

    def serialize(t, saved: set, known: dict, details: dict | None = None, ai_matches=None,
                  kf: KeywordFilter | None = None, words: list | None = None) -> dict[str, Any]:
        from etimad_monitor.normalize import normalize_text

        trust_etimad = bool(words) and all(len(w) >= 4 for w in words)
        visible = normalize_text(" ".join(t.searchable_fields().values()))
        match = kf.match_tender(t) if kf else None
        row = known.get(t.tender_id)
        return {
            "tender_id": t.tender_id, "tender_id_string": t.tender_id_string, "tender_name": t.tender_name,
            "reference_number": t.reference_number, "agency": t.agency, "branch_name": t.branch_name,
            "activity": t.activity, "tender_type": t.tender_type, "booklet_price": t.booklet_price,
            "publish_date": t.publish_date, "last_offer_date": t.last_offer_date,
            "last_enquiries_date": t.last_enquiries_date, "offers_opening_date": offer_date(t),
            "is_ugr": t.is_ugr, "external_url": t.external_url,
            "remaining_days": (t.raw or {}).get("remainingDays"),
            "etimad_url": _tender_page_url(settings.base_url, {"tender_id_string": t.tender_id_string}),
            "saved": t.tender_id in saved,
            "matched": bool(match and match.matched), "matched_keywords": match.terms if match else [],
            "in_description": trust_etimad and not t.is_ugr and not all(w in visible for w in words),
            "full_name": (details or {}).get("name") or (row["full_name"] if row else None),
            "purpose": (details or {}).get("purpose") or (row["purpose"] if row else None),
            "details": details,
            "ai_matches": ai_matches,
        }

    def known_rows(d: Database, ids: list[str]) -> dict:
        if not ids:
            return {}
        return {r["tender_id"]: r for r in d.conn.execute(
            f"SELECT tender_id, full_name, purpose FROM tenders WHERE purpose IS NOT NULL AND tender_id IN "
            f"({','.join('?' * len(ids))})", ids)}

    # ---------------------------------------------------------------- pages
    @app.get("/", response_class=HTMLResponse)
    def index():
        return (STATIC / "index.html").read_text(encoding="utf-8")

    # --------------------------------------------------------------- status
    @app.get("/api/status")
    def status():
        s = fresh_settings()
        state = s.path("storage_state")
        d = db()
        try:
            counts = d.conn.execute(
                """SELECT COUNT(*) AS seen,
                          SUM(CASE WHEN matched = 1 THEN 1 ELSE 0 END) AS matched,
                          SUM(CASE WHEN selected_by IS NOT NULL THEN 1 ELSE 0 END) AS selected,
                          SUM(needs_manual_review) AS manual
                   FROM tenders"""
            ).fetchone()
            att = d.conn.execute(
                "SELECT status, COUNT(*) AS n FROM attachments GROUP BY status"
            ).fetchall()
            last_run = d.conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        finally:
            d.close()
        return {
            "session": {
                "exists": state.exists(),
                "saved_at": datetime.fromtimestamp(state.stat().st_mtime, timezone.utc).isoformat() if state.exists() else None,
            },
            "auth_mode": s.auth_mode,
            "unverified": s.unverified_sections(),
            "server_search": bool(s.get("listing.search_param")),
            "filter_source": s.get("details.filter_source", "listing"),
            "counts": {k: (counts[k] or 0) for k in counts.keys()},
            "attachments": {r["status"]: r["n"] for r in att},
            "last_run": _row(last_run) if last_run else None,
            "job": asdict(jobs.current) if jobs.current else None,
            "default_tender_name": s.get("tender_name"),
            "max_log_id": _max_log_id(),
        }

    # -------------------------------------------------------------- tenders
    @app.get("/api/tenders")
    def tenders(q: str | None = None, scope: str = "selected", limit: int = 200):
        d = db()
        try:
            if q:
                rows = d.find_tenders_by_name(q, "contains")
            else:
                rows = d.list_tenders(matched_only=(scope == "selected"))
            return [_tender_summary(r, settings.base_url) for r in rows[: max(1, min(limit, 1000))]]
        finally:
            d.close()

    @app.get("/api/browse")
    def browse(q: str | None = None, agency: str | None = None, activity: str | None = None,
               tender_type: str | None = None, deadline_from: str | None = None, deadline_to: str | None = None,
               open_only: bool = True, matched_only: bool = False, saved_only: bool = False,
               sort: str = "deadline", page: int = 1, page_size: int = 24):
        d = db()
        try:
            rows, total = d.browse(q=q, agency=agency, activity=activity, tender_type=tender_type,
                                   deadline_from=deadline_from, deadline_to=deadline_to, open_only=open_only,
                                   matched_only=matched_only, saved_only=saved_only, sort=sort, page=page,
                                   page_size=page_size)
            last_sync = d.conn.execute(
                "SELECT finished_at, status, tenders_seen FROM runs WHERE mode = 'sync' ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            return {"total": total, "page": page, "page_size": page_size,
                    "items": [_tender_summary(r, settings.base_url) for r in rows],
                    "last_sync": _row(last_sync) if last_sync else None}
        finally:
            d.close()

    @app.get("/api/facets")
    def facets(saved_only: bool = False):
        d = db()
        try:
            return d.facets(saved_only=saved_only)
        finally:
            d.close()

    # ------------------------------------------------- live search on Etimad
    def _live_error(exc: Exception) -> HTTPException:
        from etimad_monitor.http import StopRunError

        if isinstance(exc, SearchInputError):
            return HTTPException(400, str(exc))
        if isinstance(exc, StopRunError):
            return HTTPException(503, f"توقف البحث احترازيًا: {exc}")
        return HTTPException(502, f"تعذر الاتصال بمنصة اعتماد: {exc}")

    @app.get("/api/live/lookups")
    def live_lookups(refresh: bool = False):
        try:
            return live.lookups(refresh=refresh)
        except Exception as exc:  # noqa: BLE001
            raise _live_error(exc)

    @app.post("/api/live/search")
    def live_search(req: LiveSearchRequest):
        try:
            res = live.search(req.filters, req.page, req.page_size)
        except Exception as exc:  # noqa: BLE001
            raise _live_error(exc)
        kf = KeywordFilter.from_config(load_keywords(keywords_path))
        from etimad_monitor.normalize import normalize_text

        # Etimad also searches the tender purpose («الغرض من المنافسة»), which the listing does not return.
        # A non-external result for a search of real words (4+ letters each) is a genuine text match there.
        words = normalize_text(str(req.filters.get("q") or "")).split()
        ids = [t.tender_id for t in res["tenders"]]
        d = db()
        try:
            saved = d.saved_ids(ids)
            known = known_rows(d, ids)
            cached = d.get_visitor_details(ids, scanner.details_max_age_hours)
        finally:
            d.close()
        items = [serialize(t, saved, known, cached.get(t.tender_id), kf=kf, words=words) for t in res["tenders"]]
        return {"total": res["total"], "page": res["page"], "page_size": res["page_size"],
                "pages": res["pages"], "hidden_external": res.get("hidden_external", 0), "items": items}

    @app.post("/api/live/save")
    def live_save(req: SaveRequest):
        kf = KeywordFilter.from_config(load_keywords(keywords_path))
        d = db()
        try:
            result = live.save(d, kf, req.tender_ids, fetch_details=req.fetch_details)
            for tid, det in d.get_visitor_details(result.saved, 24 * 365).items():
                d.set_summary(tid, det.get("name"), det.get("purpose"))
        except Exception as exc:  # noqa: BLE001
            raise _live_error(exc)
        finally:
            d.close()
        return asdict(result)

    @app.get("/api/live/summary/{tender_id}")
    def live_summary(tender_id: str):
        """Public details (full name, «الغرض من المنافسة», guarantees...), fetched on demand and cached."""
        from etimad_monitor.models import Tender

        d = db()
        try:
            row = d.get_tender(tender_id)
            hit = d.get_visitor_details([tender_id], scanner.details_max_age_hours).get(tender_id)
        finally:
            d.close()
        if hit:
            return hit
        tender = live.cached(tender_id)
        if tender is None and row is not None:
            tender = Tender(tender_id, tender_id_string=row["tender_id_string"], tender_name=row["tender_name"],
                            is_ugr=bool(row["is_ugr"]))
        if tender is None:
            raise HTTPException(404, "ابحث عن المنافسة أولًا")
        try:
            out = live.summary(tender)
        except Exception as exc:  # noqa: BLE001
            raise _live_error(exc)
        if out["available"]:
            d = db()
            try:
                d.put_visitor_details(tender_id, out)
                if row is not None:
                    d.set_summary(tender_id, out.get("name"), out.get("purpose"))
            finally:
                d.close()
        return out

    # ------------------------------------------------------ AI tenders scan
    def scan_payload(st: dict[str, Any], q: str | None = None) -> dict[str, Any]:
        out = {k: v for k, v in st.items() if k not in ("results", "key")}
        results = st.get("results")
        if results is None:
            return out
        words = normalize_q(q)
        ids = [r["tender"].tender_id for r in results]
        d = db()
        try:
            saved = d.saved_ids(ids)
            known = known_rows(d, ids)
        finally:
            d.close()
        items = []
        for r in results:
            item = serialize(r["tender"], saved, known, r["details"], r["ai_matches"])
            if words:
                hay = normalize_q(" ".join(str(item.get(k) or "") for k in
                                           ("tender_name", "full_name", "purpose", "agency", "reference_number")))
                if not all(w in hay for w in words):
                    continue
            items.append(item)
        out["items"] = items
        out["count"] = len(items)
        return out

    def normalize_q(text: str | None) -> list[str]:
        from etimad_monitor.normalize import normalize_text

        return normalize_text(str(text or "")).split()

    @app.post("/api/ai/scan")
    def ai_scan_start(req: AiScanRequest):
        from etimad_monitor.live_search import build_search_params

        filters = {k: v for k, v in (req.filters or {}).items() if k != "q"}
        try:
            build_search_params(settings, filters, 1, 24)  # validate before starting the thread
        except SearchInputError as exc:
            raise HTTPException(400, str(exc))
        return scan_payload(scanner.start(filters, refresh=req.refresh), (req.filters or {}).get("q"))

    @app.get("/api/ai/scan")
    def ai_scan_status(q: str | None = None):
        return scan_payload(scanner.status(), q)

    @app.get("/api/ai/taxonomy")
    def ai_taxonomy():
        data = taxonomy.load()
        return {**data, "custom": taxonomy.is_custom()}

    @app.put("/api/ai/taxonomy")
    def ai_taxonomy_save(body: dict[str, Any]):
        try:
            data = taxonomy.save(body)
        except TaxonomyError as exc:
            raise HTTPException(400, str(exc))
        return {**data, "custom": True}

    @app.post("/api/ai/taxonomy/reset")
    def ai_taxonomy_reset():
        return {**taxonomy.reset(), "custom": False}

    @app.post("/api/ai/taxonomy/check")
    def ai_taxonomy_check(req: KeywordCheck):
        return {"matches": AiMatcher(taxonomy.load()).match(req.text)}

    # ----------------------------------------------------------------- CRM
    @app.post("/api/crm/send")
    def crm_send(req: CrmRequest):
        """Placeholder: «إضافة إلى CRM» is not connected yet.

        To connect it, replace the body below: look up each tender (live.cached(id) or db().get_tender(id),
        plus db().get_visitor_details([id]) for purpose and guarantees) and send it to the CRM.
        """
        raise HTTPException(501, "زر «إضافة إلى CRM» غير مربوط بعد")

    @app.delete("/api/saved/{tender_id}")
    def unsave(tender_id: str):
        d = db()
        try:
            if not d.unsave(tender_id):
                raise HTTPException(404, "المنافسة ليست ضمن المحفوظة")
            return {"ok": True}
        finally:
            d.close()

    @app.get("/api/tenders/{tender_id}")
    def tender(tender_id: str):
        d = db()
        try:
            row = d.get_tender(tender_id)
            if row is None:
                raise HTTPException(404, "المنافسة غير موجودة")
            details = d.conn.execute(
                "SELECT component, status_code, text, fetched_at FROM tender_details WHERE tender_id = ? ORDER BY component",
                (tender_id,),
            ).fetchall()
            logs = d.conn.execute(
                "SELECT ts, level, stage, message FROM monitoring_logs WHERE tender_id = ? ORDER BY id DESC LIMIT 50",
                (tender_id,),
            ).fetchall()
            data = _tender_summary(row, settings.base_url)
            data["raw_listing"] = json.loads(row["raw_listing_json"]) if row["raw_listing_json"] else None
            data["details"] = [_row(r) for r in details]
            data["attachments"] = [_row(r) for r in d.list_attachments([tender_id])]
            data["logs"] = [_row(r) for r in logs]
            return data
        finally:
            d.close()

    @app.get("/api/attachments/{attachment_id}/file")
    def attachment_file(attachment_id: int):
        d = db()
        try:
            row = d.conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        finally:
            d.close()
        if row is None or not row["local_path"]:
            raise HTTPException(404, "الملف غير متوفر")
        path = Path(row["local_path"])
        if not path.is_absolute():
            path = settings.root / path
        root = settings.path("downloads_dir").resolve()
        path = path.resolve()
        if root not in path.parents or not path.exists():
            raise HTTPException(404, "الملف غير متوفر")
        return FileResponse(path, filename=path.name)

    # ----------------------------------------------------------------- jobs
    def _max_log_id() -> int:
        d = db()
        try:
            return d.conn.execute("SELECT COALESCE(MAX(id), 0) FROM monitoring_logs").fetchone()[0]
        finally:
            d.close()

    @app.post("/api/jobs")
    def start_job(req: JobRequest):
        s = fresh_settings()
        if s.auth_mode == "session" and not s.path("storage_state").exists():
            raise HTTPException(400, "لا توجد جلسة محفوظة. سجّل الدخول أولًا (أمر login على جهازك).")
        try:
            target = TenderTarget(name=req.tender_name, tender_id=req.tender_id, mode=req.name_match)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        params = req.model_dump()

        if req.kind == "run":
            opts = RunOptions(target=target, max_pages=req.max_pages, fetch_details=req.fetch_details,
                              download=req.download, force=req.force)

            def work():
                summary = runner(s, opts)
                return {
                    "run_id": summary.run_id, "status": summary.status, "mode": summary.mode,
                    "pages": summary.pages, "seen": summary.seen,
                    "selected": [{"tender_id": i.tender.tender_id, "tender_name": i.tender.tender_name,
                                  "selected_by": i.selected_by} for i in summary.selected],
                    "details_fetched": summary.details_fetched, "downloads": summary.downloads,
                    "warnings": summary.warnings, "error": summary.error,
                }
        elif req.kind == "sync":
            terms = [k["term"] for k in load_keywords(keywords_path).get("keywords", [])
                     if isinstance(k, dict) and k.get("term")] if req.sync_keywords else []
            opts = RunOptions(max_pages=req.sync_pages or int(s.limit("sync_pages", 5)), fetch_details=False,
                              download=False, search_terms=terms,
                              pages_per_term=int(s.limit("sync_pages_per_keyword", 1)))

            def work():
                summary = runner(s, opts)
                return {"run_id": summary.run_id, "status": summary.status, "mode": summary.mode,
                        "pages": summary.pages, "seen": summary.seen,
                        "selected": [{"tender_id": i.tender.tender_id, "tender_name": i.tender.tender_name,
                                      "selected_by": i.selected_by} for i in summary.selected],
                        "details_fetched": 0, "downloads": {}, "warnings": summary.warnings, "error": summary.error}
        elif req.kind == "discover":
            def work():
                return {"output_dir": str(discoverer(s, target, req.pages))}
        else:
            raise HTTPException(400, "kind must be run, sync or discover")
        return asdict(jobs.start(req.kind, params, _max_log_id(), work))

    @app.get("/api/jobs/current")
    def current_job():
        return asdict(jobs.current) if jobs.current else None

    @app.get("/api/logs")
    def logs(after_id: int = 0, limit: int = 200):
        d = db()
        try:
            rows = d.conn.execute(
                "SELECT * FROM monitoring_logs WHERE id > ? ORDER BY id LIMIT ?", (after_id, max(1, min(limit, 1000)))
            ).fetchall()
            return [_row(r) for r in rows]
        finally:
            d.close()

    @app.get("/api/runs")
    def runs(limit: int = 20):
        d = db()
        try:
            return [_row(r) for r in d.conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,))]
        finally:
            d.close()

    # --------------------------------------------------------------- export
    @app.post("/api/export")
    def export_(req: ExportRequest):
        from etimad_monitor.exporter import export

        fmt = req.format if req.format in ("csv", "xlsx") else "xlsx"
        d = db()
        try:
            paths = export(d, settings.path("exports_dir"), tender_name=req.tender_name or None,
                           tender_id=req.tender_id or None, name_match=req.name_match,
                           matched_only=not req.all, formats=[fmt])
        finally:
            d.close()
        main = next(p for p in paths if p.name.startswith("tenders_"))
        return FileResponse(main, filename=main.name)

    # ------------------------------------------------------------- keywords
    @app.get("/api/keywords")
    def keywords():
        return load_keywords(keywords_path)

    @app.post("/api/keywords/check")
    def check_keywords(req: KeywordCheck):
        result = KeywordFilter.from_config(load_keywords(keywords_path)).match_text(req.text)
        return {"matched": result.matched, "score": result.score,
                "hits": [h.__dict__ for h in result.hits]}

    return app


def main() -> None:  # pragma: no cover - manual entry point
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="Etimad web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3900)
    args = parser.parse_args()
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":  # pragma: no cover
    main()
