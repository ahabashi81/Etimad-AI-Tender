"""Download attachments through the authenticated browser context."""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote

from etimad_monitor.client import EtimadClient
from etimad_monitor.config import Settings
from etimad_monitor.database import Database
from etimad_monitor.http import StopRunError, host_of
from etimad_monitor.models import AttachmentLink, Tender
from etimad_monitor.normalize import slugify
from etimad_monitor.parser import parse_attachments_html
from etimad_monitor.redact import redact_url

log = logging.getLogger("etimad")

_INVALID_FS_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_EXT_BY_TYPE = {
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
}


def filename_from_content_disposition(value: str) -> str | None:
    if not value:
        return None
    m = re.search(r"filename\*\s*=\s*(?:[\w\-]+)?''([^;]+)", value, re.IGNORECASE)
    if m:
        return unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename\s*=\s*"([^"]+)"', value, re.IGNORECASE) or re.search(
        r"filename\s*=\s*([^;]+)", value, re.IGNORECASE
    )
    if m:
        return m.group(1).strip()
    return None


def safe_filename(name: str, max_len: int = 150) -> str:
    name = _INVALID_FS_CHARS.sub("_", name).strip().strip(".")
    if len(name) > max_len:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: max_len - len(ext) - 1] + "." + ext) if dot and len(ext) <= 8 else name[:max_len]
    return name or "attachment"


@dataclass
class DownloadOutcome:
    filename: str
    status: str  # downloaded | skipped_existing | needs_manual_action | blocked_host | too_large | failed
    local_path: str | None = None
    error: str | None = None


class AttachmentDownloader:
    def __init__(self, client: EtimadClient, db: Database, settings: Settings, max_downloads: int | None = None):
        self.client = client
        self.db = db
        self.settings = settings
        self.download_dir = settings.path("downloads_dir")
        self.max_downloads = int(max_downloads if max_downloads is not None else settings.limit("max_downloads_per_run", 20))
        self.max_bytes = int(float(settings.get("attachments.max_download_mb", 100)) * 1024 * 1024)
        self.downloads_made = 0

    def tender_dir(self, tender: Tender) -> Path:
        return self.download_dir / f"{safe_filename(tender.tender_id)}_{slugify(tender.tender_name, 50)}"

    def list_links(self, tender: Tender, html: str | None = None) -> list[AttachmentLink]:
        component = self.settings.get("attachments.component", "attachments")
        if html is None:
            resp = self.client.fetch_component(component, tender)
            html = resp.text
        return parse_attachments_html(html, self.settings.base_url)

    def process(self, tender: Tender, html: str | None = None) -> list[DownloadOutcome]:
        ctx = {"stage": "attachments", "tender_id": tender.tender_id, "tender_name": tender.tender_name}
        links = self.list_links(tender, html)
        log.info("found %d attachment link(s)", len(links), extra=ctx)
        outcomes: list[DownloadOutcome] = []
        for link in links:
            if self.downloads_made >= self.max_downloads:
                log.warning("max_downloads_per_run=%d reached; remaining links skipped", self.max_downloads, extra=ctx)
                break
            outcomes.append(self._download_one(tender, link, ctx))
        return outcomes

    def _record(self, tender: Tender, filename: str, link: AttachmentLink, status: str, **extra) -> None:
        self.db.save_attachment(
            tender_id=tender.tender_id,
            tender_name=tender.tender_name,
            filename=filename,
            url=redact_url(link.url),
            status=status,
            **extra,
        )

    def _download_one(self, tender: Tender, link: AttachmentLink, ctx: dict) -> DownloadOutcome:
        key_name = safe_filename(link.name)
        existing = self.db.get_attachment(tender.tender_id, key_name)
        if existing is not None and existing["status"] == "downloaded" and existing["local_path"] and Path(existing["local_path"]).exists():
            return DownloadOutcome(key_name, "skipped_existing", existing["local_path"])

        host = host_of(link.url)
        suffix = self.settings.allowed_host_suffix.lower()
        if not (host == suffix or host.endswith("." + suffix)):
            # Never send the session to other hosts; record for manual follow-up.
            self._record(tender, key_name, link, "blocked_host", error=f"host {host} not allowed")
            log.warning("skipping link on non-Etimad host %s", host, extra=ctx)
            return DownloadOutcome(key_name, "blocked_host", error=host)

        self.downloads_made += 1
        try:
            resp = self.client.download(link.url, referer=self.settings.base_url + "/")
        except StopRunError:
            raise
        except Exception as exc:
            self._record(tender, key_name, link, "failed", error=str(exc)[:500])
            log.warning("download failed for %s: %s", key_name, exc, extra=ctx)
            return DownloadOutcome(key_name, "failed", error=str(exc))

        if resp.content_type in ("text/html", "application/xhtml+xml"):
            # Probably a terms/purchase page or a JS redirect: needs a human.
            self._record(tender, key_name, link, "needs_manual_action", content_type=resp.content_type,
                         error="server returned HTML instead of a file (purchase/terms page or redirect?)")
            log.warning("%s returned HTML, marked needs_manual_action", key_name, extra=ctx)
            return DownloadOutcome(key_name, "needs_manual_action")

        if len(resp.body) > self.max_bytes:
            self._record(tender, key_name, link, "too_large", size_bytes=len(resp.body))
            return DownloadOutcome(key_name, "too_large")

        real_name = filename_from_content_disposition(resp.header("content-disposition")) or link.name
        real_name = safe_filename(real_name)
        if "." not in real_name and resp.content_type in _EXT_BY_TYPE:
            real_name += _EXT_BY_TYPE[resp.content_type]
        target_dir = self.tender_dir(tender)
        target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / real_name
        path.write_bytes(resp.body)
        digest = hashlib.sha256(resp.body).hexdigest()
        self._record(
            tender, key_name, link, "downloaded",
            local_path=str(path), sha256=digest, content_type=resp.content_type, size_bytes=len(resp.body), error=None,
        )
        log.info("downloaded %s (%d bytes, sha256 %s…)", real_name, len(resp.body), digest[:12], extra=ctx)
        return DownloadOutcome(key_name, "downloaded", str(path))
