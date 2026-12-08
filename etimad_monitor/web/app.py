"""Local web UI (FastAPI): «المنافسات» (public visitor data), «المحفوظة» and «تصنيفات الذكاء الاصطناعي»."""

from __future__ import annotations

import json
from urllib.parse import quote
from pathlib import Path
from dataclasses import asdict
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from etimad_monitor.config import load_keywords, load_settings
from etimad_monitor.database import Database
from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.logging_setup import setup_logging

STATIC = Path(__file__).parent / "static"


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
    try:
        raw = json.loads(d.pop("raw_listing_json", None) or "{}")
    except ValueError:
        raw = {}
    d["offers_opening_date"] = raw.get("offersOpeningDate")
    d["is_ugr"] = bool(d.get("is_ugr"))
    d["saved"] = bool(d.get("saved_at"))
    d["etimad_url"] = _tender_page_url(base_url, r)
    try:
        d["matched_keywords"] = json.loads(d.get("matched_keywords") or "[]")
    except ValueError:
        d["matched_keywords"] = []
    return d


def create_app(
    config_path: str | None = None,
    keywords_path: str | None = None,
    live_runner: Callable[[Callable[[Any], Any]], Any] | None = None,
) -> FastAPI:
    settings = load_settings(config_path)
    setup_logging(settings.path("logs_dir"))
    app = FastAPI(title="Etimad AI Tender Monitoring", docs_url="/api/docs", openapi_url="/api/openapi.json")

    if live_runner is None:
        from etimad_monitor.live_search import BrowserWorker

        live_runner = BrowserWorker(settings)
    from etimad_monitor.live_search import LiveSearch, SearchInputError

    live = LiveSearch(settings, live_runner)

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
            details = d.get_visitor_details([r["tender_id"] for r in rows], 24 * 365)
            items = [_tender_summary(r, settings.base_url) for r in rows]
            for it in items:
                it["details"] = details.get(it["tender_id"])
            return {"total": total, "page": page, "page_size": page_size, "items": items}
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
