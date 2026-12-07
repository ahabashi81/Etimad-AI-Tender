"""Fetch the Get*ViewComponent HTML fragments for selected tenders."""

from __future__ import annotations

import logging

from etimad_monitor.client import EtimadClient, LimitReachedError
from etimad_monitor.config import Settings
from etimad_monitor.database import Database
from etimad_monitor.http import StopRunError
from etimad_monitor.models import Tender
from etimad_monitor.parser import html_to_text

log = logging.getLogger("etimad")


class DetailFetcher:
    def __init__(self, client: EtimadClient, db: Database, settings: Settings, max_requests: int | None = None):
        self.client = client
        self.db = db
        self.settings = settings
        self.max_requests = int(max_requests if max_requests is not None else settings.limit("max_detail_requests_per_run", 30))
        self.requests_made = 0

    def enabled_components(self) -> list[str]:
        comps = self.settings.get("details.components", {}) or {}
        return [name for name, cfg in comps.items() if isinstance(cfg, dict) and cfg.get("enabled")]

    def fetch(self, tender: Tender, components: list[str] | None = None) -> dict[str, str]:
        """Fetch components, store HTML+text in tender_details, and attach text to the Tender."""
        names = components if components is not None else self.enabled_components()
        ctx = {"stage": "details", "tender_id": tender.tender_id, "tender_name": tender.tender_name}
        for name in names:
            if self.requests_made >= self.max_requests:
                raise LimitReachedError(f"max_detail_requests_per_run={self.max_requests} reached")
            self.requests_made += 1
            try:
                resp = self.client.fetch_component(name, tender)
            except StopRunError:
                raise
            except Exception as exc:  # keep going with other components
                log.warning("component %s failed: %s", name, exc, extra=ctx)
                continue
            html = resp.text
            text = html_to_text(html)
            tender.detail_text[name] = text
            self.db.save_detail(tender, name, resp.status, html, text)
            log.info("component %s: HTTP %s, %d chars of text", name, resp.status, len(text), extra=ctx)
        self.db.mark_details_fetched(tender.tender_id)
        return tender.detail_text
