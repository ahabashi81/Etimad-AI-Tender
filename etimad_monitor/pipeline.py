"""One monitoring run: listing -> select -> details -> attachments, with stop conditions."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from etimad_monitor.attachments import AttachmentDownloader
from etimad_monitor.classifier import KeywordClassifier
from etimad_monitor.client import EtimadClient, LimitReachedError
from etimad_monitor.config import Settings
from etimad_monitor.database import Database
from etimad_monitor.details import DetailFetcher
from etimad_monitor.http import StopRunError
from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.logging_setup import DatabaseLogHandler
from etimad_monitor.models import MatchResult, Tender
from etimad_monitor.tender_name import TenderTarget

log = logging.getLogger("etimad")


@dataclass
class RunOptions:
    target: TenderTarget = field(default_factory=TenderTarget)
    max_pages: int | None = None
    fetch_details: bool = True
    download: bool = True
    force: bool = False
    stop_on_first: bool = True  # single-tender mode: stop paging once the target is found
    # Sync mode: also run one server-side search per term (e.g. every keyword) after the latest pages.
    search_terms: list[str] | None = None
    pages_per_term: int = 1
    include_latest: bool = True


@dataclass
class SelectedTender:
    tender: Tender
    selected_by: str
    match: MatchResult


@dataclass
class RunSummary:
    run_id: str
    mode: str
    status: str = "running"
    pages: int = 0
    seen: int = 0
    selected: list[SelectedTender] = field(default_factory=list)
    details_fetched: int = 0
    downloads: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def exit_code(self) -> int:
        return {"ok": 0, "limit": 0, "not_found": 3, "stopped": 2}.get(self.status, 1)


class Pipeline:
    def __init__(
        self,
        client: EtimadClient,
        db: Database,
        settings: Settings,
        keyword_filter: KeywordFilter,
        detail_fetcher: DetailFetcher | None = None,
        downloader: AttachmentDownloader | None = None,
    ):
        self.client = client
        self.db = db
        self.settings = settings
        self.filter = keyword_filter
        self.classifier = KeywordClassifier(keyword_filter)
        self.details = detail_fetcher or DetailFetcher(client, db, settings)
        self.downloader = downloader or AttachmentDownloader(client, db, settings)

    # ------------------------------------------------------------------ run
    def run(self, opts: RunOptions) -> RunSummary:
        target = opts.target
        mode = "single" if target.active else ("sync" if opts.search_terms is not None else "monitor")
        summary = RunSummary(run_id=uuid.uuid4().hex[:12], mode=mode)
        handler = DatabaseLogHandler(self.db, summary.run_id)
        log.addHandler(handler)
        self.db.start_run(summary.run_id, mode, target.describe() if target.active else None)
        try:
            self._run(opts, summary)
            if summary.status == "running":
                summary.status = "ok"
        except StopRunError as exc:
            summary.status, summary.error = "stopped", str(exc)
            log.error("STOPPED: %s. No retry. Re-run `login` if the session expired.", exc, extra={"stage": "stop"})
        except LimitReachedError as exc:
            summary.status, summary.error = "limit", str(exc)
            log.warning("per-run limit reached: %s", exc, extra={"stage": "limit"})
        except Exception as exc:
            summary.status, summary.error = "failed", f"{type(exc).__name__}: {exc}"
            log.exception("run failed", extra={"stage": "error"})
        finally:
            self.db.finish_run(
                summary.run_id,
                summary.status,
                summary.error,
                pages_fetched=summary.pages,
                tenders_seen=summary.seen,
                tenders_selected=len(summary.selected),
                details_fetched=summary.details_fetched,
                downloads=summary.downloads.get("downloaded", 0),
                requests=self.client.request_count,
            )
            log.removeHandler(handler)
        return summary

    # -------------------------------------------------------------- stages
    def _run(self, opts: RunOptions, summary: RunSummary) -> None:
        target = opts.target
        single = target.active
        max_pages = opts.max_pages or int(
            self.settings.limit("single_tender_max_pages" if single else "max_pages_per_run", 10)
        )
        search_text = target.name if (single and target.name and self.client.supports_server_search) else None
        if single:
            how = "server-side search param" if search_text else "local filtering (no verified search param)"
            log.info("single-tender mode (%s): target %s, up to %d page(s), %s", self.settings.auth_mode,
                     target.describe(), max_pages, how,
                     extra={"stage": "listing", "tender_name": target.name})
        unverified = self.settings.unverified_sections()
        if unverified:
            log.info("unverified config sections in use: %s", ", ".join(unverified), extra={"stage": "config"})

        passes: list[tuple[str | None, int]] = []
        if single or opts.search_terms is None or opts.include_latest:
            passes.append((search_text, max_pages))
        if not single and opts.search_terms is not None:
            if not self.client.supports_server_search:
                log.warning("no server search param configured; keyword searches skipped", extra={"stage": "listing"})
            else:
                passes.extend((term, max(1, opts.pages_per_term)) for term in opts.search_terms if term.strip())
        seen_ids: set[str] = set()
        for pass_text, pass_pages in passes:
            if pass_text and not single:
                log.info("server search: %s", pass_text, extra={"stage": "listing"})
            if self._listing_pass(pass_text, pass_pages, opts, summary, seen_ids):
                break

        self._after_listing(opts, summary)

    def _listing_pass(self, search_text, max_pages, opts, summary, seen_ids) -> bool:
        """One paged listing walk. Returns True when the whole run should stop paging."""
        target = opts.target
        single = target.active
        for page in self.client.iter_listing(max_pages, search_text):
            summary.pages += 1
            log.info("page %d%s: %d tender(s)%s", page.page_number, f" [{search_text}]" if search_text else "",
                     len(page.tenders), f" (total {page.total_count})" if page.total_count is not None else "",
                     extra={"stage": "listing"})
            all_known = bool(page.tenders)
            found_on_page = False
            for tender in page.tenders:
                if tender.tender_id in seen_ids:
                    continue
                seen_ids.add(tender.tender_id)
                summary.seen += 1
                state = self.db.upsert_listing(tender)
                if state == "new":
                    all_known = False
                tender.detail_text.update(self.db.get_details(tender.tender_id))
                chosen = self._select(tender, target, opts)
                if chosen:
                    summary.selected.append(chosen)
                    found_on_page = True

            no_title = bool(page.tenders) and not any(t.tender_name for t in page.tenders)
            if page.page_number == 1 and no_title and not any("no tender title" in w for w in summary.warnings):
                msg = ("no tender title found in listing records with field_map.tender_name; keys seen: "
                       + ", ".join(page.record_keys[:40]))
                summary.warnings.append(msg)
                log.warning(msg, extra={"stage": "listing"})
            if single and found_on_page and opts.stop_on_first:
                return True
            if (not single and not search_text and all_known and self.settings.get("listing.sorted_newest_first")
                    and not opts.force):
                log.info("page %d had only known tenders; stopping early", page.page_number, extra={"stage": "listing"})
                return False
        return False

    def _after_listing(self, opts: RunOptions, summary: RunSummary) -> None:
        target = opts.target
        single = target.active
        if single and not summary.selected:
            summary.status = "not_found"
            msg = (f"no tender matched {target.describe()} in {summary.pages} page(s). "
                   "If the listing has no title field, run `discover`, then set field_map.tender_name, "
                   "or set details.filter_source=detail_minimal, or use --tender-id.")
            summary.warnings.append(msg)
            log.warning(msg, extra={"stage": "listing", "tender_name": target.name})
            return
        if single and len(summary.selected) > 1:
            log.warning("%d tenders matched; processing all of them. Use --name-match exact or --tender-id to narrow.",
                        len(summary.selected), extra={"stage": "listing"})

        for item in summary.selected:
            self._process(item, opts, summary)

    def _select(self, tender: Tender, target: TenderTarget, opts: RunOptions) -> SelectedTender | None:
        ctx = {"stage": "filter", "tender_id": tender.tender_id, "tender_name": tender.tender_name}
        match_stage = "listing"
        needs_text = self.settings.get("details.filter_source", "listing") == "detail_minimal" and not tender.detail_text
        if needs_text and not (target.active and target.matches_id(tender)):
            component = self.settings.get("details.minimal_component", "relations")
            self.details.fetch(tender, [component])
            match_stage = "detail_minimal"

        match = self.filter.match_tender(tender)
        if target.active:
            ok, how = target.matches(tender)
        else:
            ok, how = match.matched, ("keywords" if match.matched else None)

        cls = self.classifier.classify(tender, match)
        self.db.set_selection(
            tender,
            match=match,
            match_stage=match_stage,
            selected_by=how if ok else None,
            selected_query=target.name if (ok and target.name) else None,
            category=cls.category,
            recommendation=cls.recommendation,
            needs_manual_review=tender.is_ugr,
        )
        if not ok:
            return None
        log.info("selected by %s (keyword score %.1f: %s)", how, match.score, ", ".join(match.terms) or "-", extra=ctx)
        return SelectedTender(tender=tender, selected_by=how or "", match=match)

    def _process(self, item: SelectedTender, opts: RunOptions, summary: RunSummary) -> None:
        tender = item.tender
        ctx = {"stage": "process", "tender_id": tender.tender_id, "tender_name": tender.tender_name}
        if tender.is_ugr:
            log.warning("tender is on the external UGR platform (%s); flagged for manual review, not followed",
                        tender.external_url or "-", extra=ctx)
            return

        row = self.db.get_tender(tender.tender_id)
        already = row is not None and row["details_fetched_at"]
        if opts.fetch_details and (opts.force or opts.target.active or not already):
            self.details.fetch(tender)
            summary.details_fetched += 1
            match = self.filter.match_tender(tender)  # re-score with detail text
            cls = self.classifier.classify(tender, match)
            self.db.set_selection(
                tender, match=match, match_stage="details", selected_by=item.selected_by,
                selected_query=opts.target.name, category=cls.category, recommendation=cls.recommendation,
                needs_manual_review=tender.is_ugr,
            )
        elif already:
            log.info("details already fetched on %s; skipping (use --force to refetch)", row["details_fetched_at"], extra=ctx)

        if opts.download and self.settings.auth_mode != "session":
            if not getattr(self, "_warned_visitor_downloads", False):
                log.info("attachments need a supplier login (auth_mode=session); skipped in visitor mode", extra=ctx)
                self._warned_visitor_downloads = True
        elif opts.download:
            component = self.settings.get("attachments.component", "attachments")
            html = self.db.get_detail_html(tender.tender_id, component)
            for outcome in self.downloader.process(tender, html):
                summary.downloads[outcome.status] = summary.downloads.get(outcome.status, 0) + 1
