"""«منافسات الذكاء الاصطناعي»: find AI-related tenders among the active ones, using an editable taxonomy.

How a scan works (all requests go through the shared, rate-limited browser worker):
1. Read every listing page for the chosen filters (default: active, published in the last week).
   A tender whose name matches a taxonomy term is a candidate.
2. Search Etimad itself for each term marked ``search``. Etimad also searches «الغرض من المنافسة»,
   which the listing does not return, so its own (non-external) results become candidates too.
3. Read the public details page of each candidate (cached in the database for a day) and keep the
   tender only if a term appears in its full name or its purpose. The agency name is not used: the
   name of «الهيئة السعودية للبيانات والذكاء الاصطناعي» would otherwise match all its tenders.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from etimad_monitor.keyword_filter import KeywordRule
from etimad_monitor.models import Tender
from etimad_monitor.normalize import normalize_text

log = logging.getLogger("etimad_monitor.ai_scan")

MAX_TERM_LEN = 80
MAX_TERMS = 400


class TaxonomyError(ValueError):
    pass


class Blocked(Exception):
    """Etimad kept answering 403/429 after a cool-down."""


def validate_taxonomy(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or not isinstance(data.get("categories"), list):
        raise TaxonomyError("صيغة التصنيفات غير صحيحة")
    cats, seen_ids, count = [], set(), 0
    for i, c in enumerate(data["categories"]):
        if not isinstance(c, dict):
            raise TaxonomyError("صيغة التصنيف غير صحيحة")
        name = str(c.get("name") or "").strip()[:80]
        if not name:
            raise TaxonomyError("كل تصنيف يحتاج اسمًا")
        cid = str(c.get("id") or f"c{i + 1}").strip()[:40] or f"c{i + 1}"
        while cid in seen_ids:
            cid += "_"
        seen_ids.add(cid)
        terms, seen_terms = [], set()
        for t in c.get("terms") or []:
            if isinstance(t, str):
                t = {"term": t}
            term = str((t or {}).get("term") or "").strip()
            if not term or not normalize_text(term):
                continue
            if len(term) > MAX_TERM_LEN:
                raise TaxonomyError(f"الكلمة طويلة جدًا: {term[:30]}…")
            if normalize_text(term) in seen_terms:
                continue
            seen_terms.add(normalize_text(term))
            item: dict[str, Any] = {"term": term}
            if t.get("search"):
                item["search"] = True
            exclude = [str(e).strip()[:MAX_TERM_LEN] for e in (t.get("exclude") or []) if str(e).strip()]
            if exclude:
                item["exclude"] = exclude[:20]
            terms.append(item)
        count += len(terms)
        cats.append({"id": cid, "name": name, "terms": terms})
    if count > MAX_TERMS:
        raise TaxonomyError(f"الحد الأقصى {MAX_TERMS} كلمة")
    out = {"categories": cats}
    if data.get("_note"):
        out["_note"] = str(data["_note"])
    return out


class Taxonomy:
    """Default list in config/ai_taxonomy.json; the user's edited copy in data/ai_taxonomy.json."""

    def __init__(self, default_path: Path, user_path: Path):
        self.default_path = default_path
        self.user_path = user_path

    def load(self) -> dict[str, Any]:
        for path in (self.user_path, self.default_path):
            if path.exists():
                try:
                    return validate_taxonomy(json.loads(path.read_text(encoding="utf-8")))
                except (ValueError, TaxonomyError) as exc:
                    log.warning("taxonomy %s unreadable: %s", path, exc)
        return {"categories": []}

    def is_custom(self) -> bool:
        return self.user_path.exists()

    def save(self, data: Any) -> dict[str, Any]:
        clean = validate_taxonomy(data)
        self.user_path.parent.mkdir(parents=True, exist_ok=True)
        self.user_path.write_text(json.dumps(clean, ensure_ascii=False, indent=1), encoding="utf-8")
        return clean

    def reset(self) -> dict[str, Any]:
        if self.user_path.exists():
            self.user_path.unlink()
        return self.load()


class AiMatcher:
    def __init__(self, taxonomy: dict[str, Any]):
        self.rules: list[tuple[KeywordRule, str, bool]] = []
        for c in taxonomy.get("categories", []):
            for t in c.get("terms", []):
                try:
                    rule = KeywordRule(term=t["term"], exclude=list(t.get("exclude") or []), category=c["name"])
                except ValueError:
                    continue
                self.rules.append((rule, c["name"], bool(t.get("search"))))

    @property
    def search_terms(self) -> list[str]:
        return [r.term for r, _, s in self.rules if s]

    def match(self, *texts: str | None) -> list[dict[str, str]]:
        norm = normalize_text(" \n ".join(t for t in texts if t))
        if not norm:
            return []
        return [{"term": r.term, "category": cat} for r, cat, _ in self.rules if r.search(norm)]


class AiScanner:
    """Runs one scan at a time on a background thread; the last result is kept for ``ttl_seconds``."""

    def __init__(self, live, taxonomy: Taxonomy, db_factory: Callable[[], Any], settings,
                 now: Callable[[], float] = time.time):
        self.live = live
        self.taxonomy = taxonomy
        self.db_factory = db_factory
        cfg = settings.section("ai_scan") if hasattr(settings, "section") else {}
        self.max_pages = int(cfg.get("max_pages", 60))
        self.ttl_seconds = float(cfg.get("cache_minutes", 30)) * 60
        self.details_max_age_hours = float(cfg.get("details_max_age_hours", 24))
        # Extra spacing on top of the shared rate limiter: a scan sends dozens of requests in a row,
        # and Etimad answers 429 to a fast burst (seen 2026-12-08).
        self.min_gap = float(cfg.get("min_gap_seconds", 6))
        self.block_cooldown = float(cfg.get("block_cooldown_seconds", 120))
        self._now = now
        self._sleep = time.sleep
        self._last_call = 0.0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.state: dict[str, Any] = {"state": "idle"}

    # ---------------------------------------------------------------- public
    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.state)

    def start(self, filters: dict[str, Any], refresh: bool = False, wait: bool = False) -> dict[str, Any]:
        base = {k: v for k, v in (filters or {}).items() if k != "q" and v not in (None, "")}
        key = json.dumps(base, sort_keys=True, ensure_ascii=False)
        with self._lock:
            st = self.state
            if st.get("state") == "running":
                return dict(st)
            fresh = st.get("state") == "done" and st.get("key") == key and \
                self._now() - st.get("finished_ts", 0) < self.ttl_seconds
            if fresh and not refresh:
                return dict(st)
            self.state = {"state": "running", "key": key, "filters": base, "step": "قراءة قائمة المنافسات",
                          "done": 0, "total": 0, "started_ts": self._now()}
            self._thread = threading.Thread(target=self._run, args=(base,), name="ai-scan", daemon=True)
            self._thread.start()
            thread = self._thread
        if wait:
            thread.join()
        return self.status()

    # --------------------------------------------------------------- the scan
    def _progress(self, **kw) -> None:
        with self._lock:
            self.state.update(kw)

    def _run(self, filters: dict[str, Any]) -> None:
        try:
            result = self._scan(filters)
        except Exception as exc:  # noqa: BLE001 - reported to the page
            log.warning("AI scan failed: %s", exc, extra={"stage": "ai_scan"})
            msg = "اعتماد طلبت التمهّل (كثرة الطلبات). أعد المحاولة بعد دقائق." if isinstance(exc, Blocked) else str(exc)
            with self._lock:
                self.state.update(state="error", error=msg, finished_ts=self._now())
            return
        with self._lock:
            self.state.update(state="done", finished_ts=self._now(), step="", **result)

    def _call(self, fn: Callable[[], Any]) -> Any:
        """One request, spaced out; after a 403/429 wait once and retry, then give up (``Blocked``)."""
        from etimad_monitor.http import BlockedError

        for attempt in (1, 2):
            wait = self._last_call + self.min_gap - time.monotonic()
            if wait > 0:
                self._sleep(wait)
            try:
                return fn()
            except BlockedError as exc:
                if attempt == 2:
                    raise Blocked(str(exc)) from exc
                log.warning("Etimad asked to slow down; waiting %ss", self.block_cooldown, extra={"stage": "ai_scan"})
                self._progress(step=f"اعتماد طلبت التمهّل، ننتظر {int(self.block_cooldown)} ثانية ثم نكمل")
                self._sleep(self.block_cooldown)
            finally:
                self._last_call = time.monotonic()

    def _scan(self, filters: dict[str, Any]) -> dict[str, Any]:
        from etimad_monitor.http import StopRunError

        matcher = AiMatcher(self.taxonomy.load())
        warnings: list[str] = []
        tenders: dict[str, Tender] = {}
        name_hits: set[str] = set()
        etimad_hits: set[str] = set()

        # 1. every listing page
        page, pages, total = 1, 1, 0
        stopped = False
        while page <= pages:
            try:
                res = self._call(lambda: self.live.search(filters, page=page, page_size=24))
            except Blocked:
                if page == 1:
                    raise
                warnings.append(f"توقفت القراءة عند الصفحة {page - 1} من {pages} لأن اعتماد طلبت التمهّل. حدّث بعد دقائق.")
                stopped = True
                break
            total = res["total"]
            pages = min(res["pages"] or 1, self.max_pages)
            for t in res["tenders"]:
                tenders.setdefault(t.tender_id, t)
                if matcher.match(t.tender_name):
                    name_hits.add(t.tender_id)
            self._progress(step=f"قراءة قائمة المنافسات ({page}/{pages})", done=page, total=pages,
                           active_total=total)
            page += 1
        if not stopped and res["pages"] and res["pages"] > self.max_pages:
            warnings.append(f"قُرئت أول {self.max_pages} صفحة فقط من {res['pages']}. قلّل المدة لتغطية الكل.")

        # 2. Etimad's own search (it also searches the purpose)
        terms = matcher.search_terms
        for i, term in enumerate(terms if not stopped else [], 1):
            self._progress(step=f"البحث في اعتماد عن «{term}» ({i}/{len(terms)})", done=i, total=len(terms))
            try:
                res = self._call(lambda: self.live.search({**filters, "q": term}, page=1, page_size=24))
            except Blocked:
                warnings.append("لم يكتمل البحث بالكلمات لأن اعتماد طلبت التمهّل. حدّث بعد دقائق.")
                stopped = True
                break
            except StopRunError:
                raise
            except Exception as exc:  # noqa: BLE001 - one term should not stop the scan
                warnings.append(f"تعذر البحث عن «{term}»: {exc}")
                continue
            for t in res["tenders"]:
                tenders.setdefault(t.tender_id, t)
                if not t.is_ugr:
                    etimad_hits.add(t.tender_id)
                elif matcher.match(t.tender_name):
                    name_hits.add(t.tender_id)

        # 3. details of the candidates, then the final match on full name + purpose
        candidates = [tenders[i] for i in (name_hits | etimad_hits)]
        db = self.db_factory()
        try:
            cached = db.get_visitor_details([t.tender_id for t in candidates], self.details_max_age_hours)
            todo = [t for t in candidates if t.tender_id not in cached and not t.is_ugr and t.tender_id_string]
            for i, t in enumerate(todo if not stopped else [], 1):
                self._progress(step=f"قراءة تفاصيل المنافسات المرشحة ({i}/{len(todo)})", done=i, total=len(todo))
                try:
                    d = self._call(lambda: self.live.summary(t))
                except Blocked:
                    warnings.append("لم تُقرأ تفاصيل كل المنافسات المرشحة لأن اعتماد طلبت التمهّل. حدّث بعد دقائق.")
                    break
                except StopRunError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"{t.tender_id}: تعذر جلب التفاصيل ({exc})")
                    continue
                if d.get("available"):
                    db.put_visitor_details(t.tender_id, d)
                    cached[t.tender_id] = d
        finally:
            db.close()

        found = []
        for t in candidates:
            d = cached.get(t.tender_id) or {}
            matches = matcher.match(d.get("name") or t.tender_name, d.get("purpose"))
            if not matches:
                continue
            found.append({"tender": t, "details": d or None, "ai_matches": matches})
        found.sort(key=lambda x: str(x["tender"].publish_date or ""), reverse=True)
        log.info("AI scan: %d of %d active tenders (%d candidates)", len(found), total, len(candidates),
                 extra={"stage": "ai_scan"})
        return {"active_total": total, "results": found, "warnings": warnings, "candidates": len(candidates)}
