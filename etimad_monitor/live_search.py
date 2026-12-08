"""Live search on Etimad's public tender listing, then save only the tenders the user picks.

Nothing is written to the database by a search. Results are kept in memory (by tenderId) so the
user can tick some of them and save those, optionally with the public details page.

Search parameter names were verified on 2026-12-07 against the visitor search form (frmSearch)
on /Tender/AllTendersForVisitor; they are configurable under ``live_search.params``.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from etimad_monitor.client import EtimadClient
from etimad_monitor.config import Settings
from etimad_monitor.database import Database
from etimad_monitor.http import RateLimiter, StopRunError
from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.models import Tender
from etimad_monitor.normalize import normalize_text

log = logging.getLogger("etimad")

# Fixed option lists of the Etimad search form (values verified on the visitor page).
CATEGORY_OPTIONS = [
    {"value": "0", "label": "الكل"},
    {"value": "2", "label": "المنافسات النشطة (تقديم العروض)"},
    {"value": "8", "label": "المنافسات المنتهية (الكل)"},
    {"value": "3", "label": "مرحلة فتح العروض"},
    {"value": "4", "label": "مرحلة فحص العروض"},
    {"value": "5", "label": "مرحلة الترسية"},
    {"value": "6", "label": "تم إعلان الترسية"},
]
BOOKLET_OPTIONS = [
    {"value": "0", "label": "مجانًا"},
    {"value": "1", "label": "1 - 1,000"},
    {"value": "2", "label": "1,001 - 10,000"},
    {"value": "3", "label": "10,001 - 20,000"},
    {"value": "4", "label": "20,001 - 40,000"},
    {"value": "5", "label": "40,001 - 50,000"},
    {"value": "6", "label": "أكثر من 50,000"},
]
PUBLISH_DATE_OPTIONS = [
    {"value": "1", "label": "في أي وقت"},
    {"value": "2", "label": "منذ يومين"},
    {"value": "3", "label": "منذ أسبوع"},
    {"value": "4", "label": "منذ شهر"},
    {"value": "5", "label": "منذ 3 شهور"},
]

_TEXT_KEYS = {"q", "tender_number", "reference_number"}
_ID_KEYS = {"agency_code", "activity_id", "type_id", "area_id", "category", "booklet_range", "publish_date"}
_DATE_KEYS = {"deadline_from", "deadline_to"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ID_RE = re.compile(r"^\d{1,20}$")


class SearchInputError(ValueError):
    """A filter value is not acceptable (shown to the user as-is)."""


def build_search_params(settings: Settings, filters: dict[str, Any], page: int, page_size: int,
                        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> dict[str, Any]:
    """Map UI filters to Etimad query parameters, validating every value."""
    cfg = settings.section("live_search")
    names: dict[str, str] = cfg.get("params") or {}
    sizes = [int(x) for x in cfg.get("page_sizes") or [24]]
    if page_size not in sizes:
        raise SearchInputError(f"عدد النتائج في الصفحة يجب أن يكون أحد: {sizes}")
    max_page = int(cfg.get("max_page", 300))
    if not 1 <= page <= max_page:
        raise SearchInputError(f"رقم الصفحة يجب أن يكون بين 1 و {max_page}")

    params: dict[str, Any] = dict(cfg.get("fixed_params") or {})
    for key, raw in (filters or {}).items():
        if key not in names:
            raise SearchInputError(f"فلتر غير معروف: {key}")
        value = "" if raw is None else str(raw).strip()
        if not value:
            continue
        if key in _TEXT_KEYS:
            if len(value) > 200:
                raise SearchInputError("نص البحث طويل جدًا")
        elif key in _ID_KEYS:
            if not _ID_RE.match(value):
                raise SearchInputError(f"قيمة غير صالحة للفلتر {key}")
        elif key in _DATE_KEYS:
            if not _DATE_RE.match(value):
                raise SearchInputError("التاريخ يجب أن يكون بصيغة YYYY-MM-DD")
        params[names[key]] = value
    publish = names.get("publish_date")
    if publish and publish not in params and cfg.get("default_publish_date_id") is not None:
        params[publish] = cfg["default_publish_date_id"]
    listing = settings.section("listing")
    params[listing.get("page_size_param", "PageSize")] = page_size
    params[listing.get("page_param", "pageNumber")] = page
    if listing.get("cache_buster_param"):
        params[listing["cache_buster_param"]] = clock_ms()
    return params


def _normalize_lookup(kind: str, payload: Any) -> list[dict[str, str]]:
    """Turn each lookup endpoint's own shape into [{value, label}]."""
    items = payload if isinstance(payload, list) else []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if kind == "agencies":
            value, label = it.get("agencyCode"), it.get("nameArabic") or it.get("nameEnglish")
        elif kind == "activities":
            value, label = it.get("value"), it.get("text")
        elif kind == "types":
            value, label = it.get("tenderTypeId"), it.get("tenderTypeName")
        elif kind == "areas":
            value, label = it.get("id"), it.get("name")
        else:
            continue
        if value not in (None, "") and label:
            out.append({"value": str(value), "label": str(label).strip()})
    return out


def drop_unrelated_external(tenders: list[Tender], query: Any) -> tuple[list[Tender], int]:
    """Etimad returns its external-platform (UGRP) tenders for ANY MultipleSearch text (verified
    2026-12-08: a nonsense word returned the same 24 UGRP tenders). Keep an external tender only if
    every word of the search text appears in the fields we receive."""
    words = normalize_text(str(query or "")).split()
    if not words:
        return list(tenders), 0
    kept = []
    for t in tenders:
        if t.is_ugr:
            blob = normalize_text(" ".join([*t.searchable_fields().values(), t.reference_number or ""]))
            if not all(w in blob for w in words):
                continue
        kept.append(t)
    return kept, len(tenders) - len(kept)


@dataclass
class SaveResult:
    saved: list[str] = field(default_factory=list)
    details_fetched: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


Runner = Callable[[Callable[[EtimadClient], Any]], Any]


class LiveSearch:
    """Search Etimad live and save picked results. ``run(fn)`` executes ``fn(client)`` on the browser thread."""

    CACHE_SIZE = 3000

    def __init__(self, settings: Settings, run: Runner, lookups_path: Path | None = None,
                 now: Callable[[], float] = time.time):
        self.settings = settings
        self.run = run
        self.lookups_path = lookups_path or (settings.path("db_path").parent / "lookups.json")
        self._now = now
        self._cache: "OrderedDict[str, Tender]" = OrderedDict()
        self._summaries: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- search
    def search(self, filters: dict[str, Any], page: int = 1, page_size: int = 24) -> dict[str, Any]:
        params = build_search_params(self.settings, filters, page, page_size)
        cfg = self.settings.section("live_search")

        def work(client: EtimadClient):
            resp = client.get(client.url(cfg.get("path", "/Tender/AllSupplierTendersForVisitorAsync")), params,
                              expect="json", referer=client.url(cfg.get("referer_path") or "/"))
            return client.parse_listing_response(resp, page)

        listing = self.run(work)
        with self._lock:
            for t in listing.tenders:
                self._cache[t.tender_id] = t
                self._cache.move_to_end(t.tender_id)
            while len(self._cache) > self.CACHE_SIZE:
                self._cache.popitem(last=False)
        total = listing.total_count if listing.total_count is not None else len(listing.tenders)
        tenders, hidden = drop_unrelated_external(listing.tenders, (filters or {}).get("q"))
        log.info("live search page %d: %d results of %s (%d external results without the search text hidden)",
                 page, len(tenders), total, hidden, extra={"stage": "live_search"})
        return {"total": total, "page": page, "page_size": page_size, "hidden_external": hidden,
                "pages": max(1, -(-total // page_size)) if total else 0, "tenders": tenders}

    def cached(self, tender_id: str) -> Tender | None:
        with self._lock:
            return self._cache.get(str(tender_id))

    # --------------------------------------------------------------- summary
    def summary(self, tender: Tender) -> dict[str, Any]:
        """Public details of one tender (full name, «الغرض من المنافسة», guarantees...), cached in memory."""
        from etimad_monitor.http import SessionExpiredError, UnexpectedResponseError
        from etimad_monitor.parser import parse_visitor_summary

        out: dict[str, Any] = {"tender_id": tender.tender_id, "available": False, "name": None, "purpose": None,
                               "reason": None}
        if tender.is_ugr or not tender.tender_id_string:
            out["reason"] = "هذه المنافسة على منصة خارجية، وتفاصيلها غير متاحة للزوار"
            return out
        with self._lock:
            hit = self._summaries.get(tender.tender_id)
        if hit is not None:
            return dict(hit)

        def work(client: EtimadClient):
            try:
                return client.fetch_component("visitor_page", tender).text
            except SessionExpiredError:
                return None
            except UnexpectedResponseError as exc:
                if "redirect" in str(exc):  # seen: 302 to /Tender/Index for some new tenders
                    return ""
                raise

        html = self.run(work)
        parsed = parse_visitor_summary(html)
        if parsed is None:
            out["reason"] = ("صفحة التفاصيل العامة غير متاحة لهذه المنافسة حاليًا" if html == ""
                             else "صفحة التفاصيل تطلب تسجيل الدخول لهذه المنافسة")
            return out
        out.update(parsed)
        out["available"] = True
        with self._lock:
            self._summaries[tender.tender_id] = dict(out)
            while len(self._summaries) > self.CACHE_SIZE:
                self._summaries.popitem(last=False)
        return out

    # --------------------------------------------------------------- lookups
    def lookups(self, refresh: bool = False) -> dict[str, Any]:
        cfg = self.settings.section("live_search")
        ttl = float(cfg.get("lookups_ttl_hours", 24)) * 3600
        cached = None
        if self.lookups_path.exists():
            try:
                cached = json.loads(self.lookups_path.read_text(encoding="utf-8"))
            except ValueError:
                cached = None
        if cached and not refresh and self._now() - float(cached.get("fetched_at", 0)) < ttl:
            data = cached["data"]
        else:
            paths: dict[str, str] = cfg.get("lookups") or {}

            def work(client: EtimadClient):
                out = {}
                for kind, path in paths.items():
                    try:
                        resp = client.get(client.url(path), None, expect="json",
                                          referer=client.url(cfg.get("referer_path") or "/"))
                        out[kind] = _normalize_lookup(kind, json.loads(resp.text))
                    except StopRunError:
                        raise
                    except Exception as exc:  # one missing list should not break the page
                        log.warning("lookup %s failed: %s", kind, exc, extra={"stage": "live_search"})
                        out[kind] = []
                return out

            try:
                data = self.run(work)
            except StopRunError:
                if cached:
                    data = cached["data"]
                else:
                    raise
            else:
                if any(data.values()):
                    self.lookups_path.parent.mkdir(parents=True, exist_ok=True)
                    self.lookups_path.write_text(json.dumps({"fetched_at": self._now(), "data": data},
                                                            ensure_ascii=False), encoding="utf-8")
        return {**data, "categories": CATEGORY_OPTIONS, "booklet_ranges": BOOKLET_OPTIONS,
                "publish_dates": PUBLISH_DATE_OPTIONS,
                "default_publish_date": str(cfg.get("default_publish_date_id", 5)),
                "page_sizes": cfg.get("page_sizes") or [24]}

    # ------------------------------------------------------------------ save
    def save(self, db: Database, keyword_filter: KeywordFilter, tender_ids: list[str],
             fetch_details: bool = False) -> SaveResult:
        cfg = self.settings.section("live_search")
        cap = int(cfg.get("max_save_per_request", 50))
        ids = list(dict.fromkeys(str(t) for t in tender_ids))
        if not ids:
            raise SearchInputError("لم تختر أي منافسة")
        if len(ids) > cap:
            raise SearchInputError(f"الحد الأقصى {cap} منافسة في المرة الواحدة")
        result = SaveResult()
        picked: list[Tender] = []
        for tid in ids:
            tender = self.cached(tid)
            if tender is None:
                result.missing.append(tid)
                continue
            db.upsert_listing(tender)
            match = keyword_filter.match_tender(tender)
            db.set_selection(tender, match=match, match_stage="listing", selected_by="manual",
                             needs_manual_review=tender.is_ugr)
            picked.append(tender)
        db.mark_saved([t.tender_id for t in picked])
        result.saved = [t.tender_id for t in picked]
        for t in picked:
            log.info("saved from live search", extra={"stage": "live_search", "tender_id": t.tender_id,
                                                       "tender_name": t.tender_name})

        if fetch_details and picked:
            from etimad_monitor.parser import html_to_text, parse_visitor_summary

            max_details = int(self.settings.limit("max_detail_requests_per_run", 30))
            todo = []
            have = db.get_visitor_details([t.tender_id for t in picked], 24)
            for t in picked:
                if t.tender_id in have:  # already read for the tenders page; no second request
                    db.set_summary(t.tender_id, have[t.tender_id].get("name"), have[t.tender_id].get("purpose"))
                    db.mark_details_fetched(t.tender_id)
                    result.details_fetched.append(t.tender_id)
                elif t.is_ugr or not t.tender_id_string:
                    result.warnings.append(f"{t.tender_id}: لا توجد صفحة تفاصيل عامة لهذه المنافسة")
                elif len(todo) >= max_details:
                    result.warnings.append(f"تم الوصول إلى حد طلبات التفاصيل ({max_details})")
                    break
                else:
                    todo.append(t)

            def work(client: EtimadClient):
                # Network only on the browser thread; the database stays on the caller's thread.
                fetched = []
                for t in todo:
                    try:
                        fetched.append((t, client.fetch_component("visitor_page", t), None))
                    except StopRunError as exc:
                        fetched.append((t, None, exc))
                        break
                    except Exception as exc:  # noqa: BLE001 - keep going with the others
                        fetched.append((t, None, exc))
                return fetched

            for t, resp, err in self.run(work):
                if err is not None:
                    result.warnings.append(f"{t.tender_id}: تعذر جلب التفاصيل ({err})")
                    continue
                text = html_to_text(resp.text)
                t.detail_text["visitor_page"] = text
                db.save_detail(t, "visitor_page", resp.status, resp.text, text)
                db.mark_details_fetched(t.tender_id)
                summary = parse_visitor_summary(resp.text)
                if summary:
                    db.set_summary(t.tender_id, summary.get("name"), summary.get("purpose"))
                    db.put_visitor_details(t.tender_id, {**summary, "tender_id": t.tender_id, "available": True})
                match = keyword_filter.match_tender(t)  # re-score with the details text
                db.set_selection(t, match=match, match_stage="details", selected_by="manual",
                                 needs_manual_review=t.is_ugr)
                result.details_fetched.append(t.tender_id)
        return result


class BrowserWorker:
    """Owns one Playwright browser on a dedicated thread (the sync API is thread-bound).

    Jobs run one at a time, so all live-search requests share one rate limiter. The browser is
    closed after ``idle_seconds`` without work and relaunched on the next job.
    """

    def __init__(self, settings: Settings, idle_seconds: float = 600):
        self.settings = settings
        self.idle_seconds = idle_seconds
        self._jobs: "queue.Queue[tuple[Callable[[EtimadClient], Any], Future]]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        cfg = settings.section("live_search")
        self._limiter = RateLimiter(cfg.get("delay_min_seconds", 2), cfg.get("delay_max_seconds", 4))

    def __call__(self, fn: Callable[[EtimadClient], Any], timeout: float = 300) -> Any:
        fut: Future = Future()
        with self._start_lock:
            self._jobs.put((fn, fut))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="etimad-live-search", daemon=True)
                self._thread.start()
        return fut.result(timeout=timeout)

    def _loop(self) -> None:  # pragma: no cover - needs a real browser
        from playwright.sync_api import sync_playwright

        from etimad_monitor.http import PlaywrightRequester

        try:
            first = self._jobs.get(timeout=5)
        except queue.Empty:
            return
        try:
            with sync_playwright() as p:
                channel = self.settings.get("browser.channel")  # e.g. "msedge" on the host; bundled Chromium in Docker
                browser = p.chromium.launch(headless=True, **({"channel": channel} if channel else {}))
                context = browser.new_context(locale="ar-SA")  # public endpoints: no login, no cookies
                client = EtimadClient(PlaywrightRequester(context), self.settings, rate_limiter=self._limiter)
                job = first
                try:
                    while job is not None:
                        fn, fut = job
                        if fut.set_running_or_notify_cancel():
                            try:
                                fut.set_result(fn(client))
                            except BaseException as exc:  # noqa: BLE001 - hand every error to the caller
                                fut.set_exception(exc)
                        try:
                            job = self._jobs.get(timeout=self.idle_seconds)
                        except queue.Empty:
                            with self._start_lock:  # retire this thread unless a job just arrived
                                try:
                                    job = self._jobs.get_nowait()
                                except queue.Empty:
                                    self._thread = None
                                    job = None
                finally:
                    browser.close()
        except BaseException as exc:  # browser failed to start: fail the waiting job(s)
            log.error("live search browser failed: %s", exc, extra={"stage": "live_search"})
            if not first[1].done():
                first[1].set_exception(exc)
            while True:
                try:
                    _, fut = self._jobs.get_nowait()
                except queue.Empty:
                    break
                fut.set_exception(exc)
