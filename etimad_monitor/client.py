"""Data-access layer for tenders.etimad.sa (listing, View Components, downloads)."""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Iterator

from etimad_monitor.config import Settings
from etimad_monitor.http import (
    BlockedError,
    HttpResponse,
    NetworkError,
    RateLimiter,
    Requester,
    SessionExpiredError,
    StopRunError,
    UnexpectedResponseError,
    check_response,
)
from etimad_monitor.models import ListingPage, Tender
from etimad_monitor.parser import ParseError, parse_listing
from etimad_monitor.redact import redact_url

log = logging.getLogger("etimad")


class LimitReachedError(Exception):
    """A per-run budget (pages/details/downloads) is exhausted."""


class EtimadClient:
    def __init__(
        self,
        requester: Requester,
        settings: Settings,
        rate_limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
    ):
        self.requester = requester
        self.settings = settings
        self.rate_limiter = rate_limiter or RateLimiter(
            settings.limit("request_delay_min_seconds", 3), settings.limit("request_delay_max_seconds", 6)
        )
        self._sleep = sleep
        self._clock_ms = clock_ms
        self.request_count = 0

    # ----------------------------------------------------------------- core
    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        expect: str = "html",
        follow_redirects: bool = False,
        extra_headers: dict[str, str] | None = None,
        referer: str | None = None,
    ) -> HttpResponse:
        """GET with rate limiting, retry on 5xx/network errors only, and stop-condition checks."""
        attempts = int(self.settings.limit("retry_max_attempts", 2))
        backoff = list(self.settings.limit("retry_backoff_seconds", [30, 120]) or [30])
        timeout = float(self.settings.limit("request_timeout_seconds", 60))
        headers = self.settings.request_headers()
        if expect != "json":
            headers.pop("Accept", None)
        if referer:
            headers["Referer"] = referer
        if extra_headers:
            headers.update(extra_headers)

        last_error: Exception | None = None
        for attempt in range(attempts + 1):
            self.rate_limiter.wait()
            self.request_count += 1
            try:
                resp = self.requester.get(
                    url, params=params, headers=headers, follow_redirects=follow_redirects, timeout_seconds=timeout
                )
            except NetworkError as exc:
                last_error = exc
                log.warning("network error (attempt %d/%d): %s", attempt + 1, attempts + 1, exc, extra={"stage": "http"})
            else:
                if resp.status >= 500:
                    last_error = UnexpectedResponseError(f"HTTP {resp.status} from {redact_url(resp.url)}")
                    log.warning("server error (attempt %d/%d): HTTP %s", attempt + 1, attempts + 1, resp.status,
                                extra={"stage": "http"})
                else:
                    check_response(
                        resp,
                        expect=expect,
                        login_host=self.settings.login_host,
                        captcha_markers=self.settings.get("stop_markers.captcha", []),
                    )
                    return resp
            if attempt < attempts:
                self._sleep(float(backoff[min(attempt, len(backoff) - 1)]))
        assert last_error is not None
        raise last_error

    def _referer(self, section: str) -> str:
        # UNVERIFIED: which Referer the site expects. Configure <section>.referer_path after discovery.
        return self.url(self.settings.get(f"{section}.referer_path") or "/")

    def url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return self.settings.base_url + "/" + path.lstrip("/")

    # -------------------------------------------------------------- listing
    def listing_params(self, page_number: int, search_text: str | None = None) -> dict[str, Any]:
        cfg = self.settings.section("listing")
        params: dict[str, Any] = {}
        if cfg.get("page_size_param"):
            params[cfg["page_size_param"]] = cfg.get("page_size", 6)
        if cfg.get("publish_date_param") and cfg.get("publish_date_id") is not None:
            params[cfg["publish_date_param"]] = cfg["publish_date_id"]
        params[cfg.get("page_param", "pageNumber")] = page_number
        params.update(cfg.get("extra_params") or {})
        if search_text and cfg.get("search_param"):
            params[cfg["search_param"]] = search_text
        if cfg.get("cache_buster_param"):
            params[cfg["cache_buster_param"]] = self._clock_ms()
        return params

    @property
    def supports_server_search(self) -> bool:
        return bool(self.settings.get("listing.search_param"))

    def fetch_listing_raw(self, page_number: int, search_text: str | None = None) -> HttpResponse:
        cfg = self.settings.section("listing")
        path = cfg.get("path", "/Tender/AllSupplierTendersForVisitorAsync")
        if self.settings.auth_mode == "session" and cfg.get("session_path"):
            path = cfg["session_path"]
        return self.get(
            self.url(path),
            self.listing_params(page_number, search_text),
            expect="json",
            referer=self._referer("listing"),
        )

    def parse_listing_response(self, resp: HttpResponse, page_number: int) -> ListingPage:
        cfg = self.settings.section("listing")
        try:
            return parse_listing(
                resp.body,
                field_map=self.settings.section("field_map"),
                envelope_keys=cfg.get("envelope_keys", []),
                total_count_keys=cfg.get("total_count_keys", []),
                page_count_keys=cfg.get("page_count_keys", []),
                page_number=page_number,
            )
        except ParseError as exc:
            raise UnexpectedResponseError(str(exc)) from exc

    def fetch_listing_page(self, page_number: int, search_text: str | None = None) -> ListingPage:
        return self.parse_listing_response(self.fetch_listing_raw(page_number, search_text), page_number)

    def iter_listing(self, max_pages: int, search_text: str | None = None, start_page: int = 1) -> Iterator[ListingPage]:
        page_size = int(self.settings.get("listing.page_size", 6) or 6)
        for page_number in range(start_page, start_page + max_pages):
            page = self.fetch_listing_page(page_number, search_text)
            yield page
            if not page.tenders:
                return
            if page.page_count is not None and page_number >= page.page_count:
                return
            if page.total_count is not None and page_number * page_size >= page.total_count:
                return

    # ------------------------------------------------------- detail components
    def component_request(self, name: str, tender: Tender) -> tuple[str, dict[str, Any]]:
        comp = self.settings.get(f"details.components.{name}")
        if not comp:
            raise KeyError(f"details.components.{name} is not configured")
        values = {
            "tender_id": tender.tender_id or "",
            "tender_id_string": tender.tender_id_string or tender.tender_id or "",
            "reference_number": tender.reference_number or "",
        }
        params = {k: str(v).format(**values) for k, v in (comp.get("params") or {}).items()}
        return self.url(comp["path"]), params

    def fetch_component(self, name: str, tender: Tender) -> HttpResponse:
        url, params = self.component_request(name, tender)
        return self.get(url, params, expect="html", referer=self._referer("details"))

    # -------------------------------------------------------------- download
    def download(self, url: str, referer: str | None = None) -> HttpResponse:
        return self.get(url, None, expect="binary", follow_redirects=True, referer=referer)


__all__ = [
    "EtimadClient",
    "LimitReachedError",
    "StopRunError",
    "SessionExpiredError",
    "BlockedError",
]
