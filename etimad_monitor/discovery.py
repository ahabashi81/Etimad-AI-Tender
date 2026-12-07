"""Discovery mode: dump raw (redacted) responses so the unverified config can be checked.

Two tools:
* ``run_discovery``  – calls the configured endpoints once (1 listing page + the
  View Components of one tender) and writes the redacted responses plus a
  field summary to data/raw/<timestamp>/.
* ``capture_network`` – opens a visible, logged-in browser; you click around
  (open a tender, click an attachment) and every request/response to *.etimad.sa
  is recorded (redacted). This answers questions we cannot guess, e.g. the real
  attachment download request.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from etimad_monitor.client import EtimadClient
from etimad_monitor.config import Settings
from etimad_monitor.http import HttpResponse, StopRunError, host_of
from etimad_monitor.models import Tender
from etimad_monitor.parser import find_records, html_to_text, parse_attachments_html
from etimad_monitor.redact import redact_headers, redact_json, redact_text, redact_url
from etimad_monitor.tender_name import TenderTarget

log = logging.getLogger("etimad")


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    return {bool: "bool", int: "int", float: "float", str: "str", list: "list", dict: "object"}.get(type(value), type(value).__name__)


def summarize_json(payload: Any, envelope_keys: list[str]) -> dict[str, Any]:
    """Shape of the listing response: envelope keys and, per record field, its type + a short redacted sample."""
    summary: dict[str, Any] = {
        "top_level_type": _type_name(payload),
        "top_level_keys": list(payload.keys()) if isinstance(payload, dict) else None,
    }
    records = find_records(payload, envelope_keys) if isinstance(payload, (dict, list)) else []
    summary["record_count"] = len(records)
    fields: dict[str, Any] = {}
    for record in records:
        for key, value in record.items():
            info = fields.setdefault(key, {"types": [], "sample": None})
            t = _type_name(value)
            if t not in info["types"]:
                info["types"].append(t)
            if info["sample"] in (None, "") and value not in (None, ""):
                sample = redact_json({key: value})[key]
                info["sample"] = (str(sample)[:120]) if not isinstance(sample, (int, float, bool)) else sample
    summary["record_fields"] = fields
    return summary


def _meta(resp: HttpResponse, params: dict | None = None) -> dict[str, Any]:
    return {
        "status": resp.status,
        "url": redact_url(resp.url),
        "params": redact_json(params or {}),
        "content_type": resp.content_type,
        "response_headers": redact_headers(resp.headers),
        "bytes": len(resp.body),
    }


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run_discovery(
    client: EtimadClient,
    settings: Settings,
    out_root: Path,
    *,
    target: TenderTarget | None = None,
    pages: int = 1,
) -> Path:
    out_dir = out_root / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = target or TenderTarget()
    report: dict[str, Any] = {"listing": [], "tender": None, "components": {}, "attachment_links": [], "notes": []}
    chosen: Tender | None = None
    search_text = target.name if (target.name and client.supports_server_search) else None

    for page_number in range(1, pages + 1):
        resp = client.fetch_listing_raw(page_number, search_text)
        params = client.listing_params(page_number, search_text)
        try:
            payload = json.loads(resp.body)
        except json.JSONDecodeError:
            payload = None
        if payload is not None:
            _write(out_dir / f"listing_page_{page_number}.json",
                   json.dumps(redact_json(payload), ensure_ascii=False, indent=2))
            summary = summarize_json(payload, settings.get("listing.envelope_keys", []))
            _write(out_dir / f"listing_page_{page_number}_fields.json", json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            _write(out_dir / f"listing_page_{page_number}.txt", redact_text(resp.text))
            report["notes"].append(f"page {page_number} was not JSON")
        report["listing"].append(_meta(resp, params))
        page = client.parse_listing_response(resp, page_number)
        if chosen is None:
            for t in page.tenders:
                if not target.active or target.matches(t, include_details=False)[0]:
                    chosen = t
                    break
        if not page.tenders:
            break

    if chosen is None:
        report["notes"].append(
            f"no tender chosen for components (target: {target.describe()}); the listing may lack a title field."
        )
    else:
        report["tender"] = {"tender_id": chosen.tender_id, "tender_id_string": chosen.tender_id_string,
                            "tender_name": chosen.tender_name}
        comps = settings.get("details.components", {}) or {}
        for name in comps:  # every configured component, enabled or not
            url, params = client.component_request(name, chosen)
            try:
                resp = client.fetch_component(name, chosen)
            except StopRunError:
                raise
            except Exception as exc:
                report["components"][name] = {"error": str(exc), "url": redact_url(url), "params": params}
                continue
            _write(out_dir / f"component_{name}.html", redact_text(resp.text))
            _write(out_dir / f"component_{name}.txt", html_to_text(resp.text))
            report["components"][name] = _meta(resp, params)
            if name == settings.get("attachments.component", "attachments"):
                links = parse_attachments_html(resp.text, settings.base_url)
                report["attachment_links"] = [{"name": l.name, "url": redact_url(l.url)} for l in links]

    report["requests_made"] = client.request_count
    _write(out_dir / "discovery_report.json", json.dumps(report, ensure_ascii=False, indent=2))
    log.info("discovery output written to %s", out_dir, extra={"stage": "discover"})
    return out_dir


def capture_network(
    context,
    settings: Settings,
    out_root: Path,
    *,
    start_url: str | None = None,
    wait_for_user: Callable[[str], str] = input,
) -> Path:
    """Record (redacted) every *.etimad.sa request/response while the user browses manually."""
    out_dir = out_root / ("capture_" + datetime.now().strftime("%Y%m%d_%H%M%S"))
    bodies = out_dir / "bodies"
    bodies.mkdir(parents=True, exist_ok=True)
    suffix = settings.allowed_host_suffix.lower()
    entries: list[dict[str, Any]] = []

    def on_response(response) -> None:
        try:
            host = host_of(response.url)
            if not (host == suffix or host.endswith("." + suffix)):
                return
            request = response.request
            entry: dict[str, Any] = {
                "n": len(entries) + 1,
                "method": request.method,
                "url": redact_url(response.url),
                "resource_type": request.resource_type,
                "status": response.status,
                "request_headers": redact_headers(request.headers),
                "response_headers": redact_headers(response.headers),
                "post_data": redact_text(request.post_data or "")[:2000] or None,
            }
            ctype = (response.headers.get("content-type") or "").lower()
            if request.resource_type in ("xhr", "fetch", "document") and ("json" in ctype or "html" in ctype):
                try:
                    text = response.text()
                    if "json" in ctype:
                        try:
                            text = json.dumps(redact_json(json.loads(text)), ensure_ascii=False, indent=2)
                        except ValueError:
                            text = redact_text(text)
                    else:
                        text = redact_text(text)
                    name = f"{entry['n']:04d}.{'json' if 'json' in ctype else 'html'}"
                    (bodies / name).write_text(text, encoding="utf-8")
                    entry["body_file"] = f"bodies/{name}"
                except Exception as exc:  # redirects / bodies unavailable
                    entry["body_error"] = str(exc)[:200]
            elif "content-disposition" in {k.lower() for k in response.headers}:
                entry["download"] = True  # metadata only; the file itself is not saved
            entries.append(entry)
        except Exception as exc:  # pragma: no cover - never break the browser session
            log.debug("capture error: %s", exc)

    context.on("response", on_response)
    page = context.new_page()
    page.goto(start_url or settings.base_url + "/")
    print("\n" + "=" * 70)
    print("تصفح يدويًا: افتح منافسة، افتح تبويب المرفقات، اضغط على مرفق. ثم اضغط Enter هنا.")
    print("Browse manually: open a tender, its attachments tab, click a file. Then press Enter here.")
    print("=" * 70)
    wait_for_user("> ")
    (out_dir / "network_log.json").write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("captured %d responses to %s", len(entries), out_dir, extra={"stage": "capture"})
    return out_dir
