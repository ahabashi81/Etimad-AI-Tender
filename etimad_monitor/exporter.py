"""CSV / Excel export of tenders and attachments."""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Iterable

from etimad_monitor.database import Database
from etimad_monitor.normalize import slugify

TENDER_COLUMNS = [
    "tender_id", "tender_id_string", "tender_name", "reference_number", "agency", "branch_name",
    "status_id", "publish_date", "last_offer_date", "activity", "is_ugr", "external_url",
    "matched", "match_score", "matched_keywords", "match_stage", "selected_by", "category",
    "recommendation", "needs_manual_review", "details_fetched_at", "first_seen", "last_seen", "last_updated",
]
ATTACHMENT_COLUMNS = [
    "tender_id", "tender_name", "filename", "status", "local_path", "sha256", "content_type",
    "size_bytes", "url", "error", "downloaded_at",
]


def _keywords_display(value: str | None) -> str:
    if not value:
        return ""
    try:
        hits = json.loads(value)
    except (TypeError, ValueError):
        return value
    return ", ".join(f"{h.get('term')} ({h.get('field')})" for h in hits)


def _tender_rows(rows) -> list[dict]:
    out = []
    for r in rows:
        d = {c: r[c] for c in TENDER_COLUMNS}
        d["matched_keywords"] = _keywords_display(d["matched_keywords"])
        out.append(d)
    return out


def _attachment_rows(rows) -> list[dict]:
    return [{c: r[c] for c in ATTACHMENT_COLUMNS} for r in rows]


def write_csv(path: Path, columns: list[str], rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig so Excel shows Arabic correctly when opening the CSV directly.
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return path


def write_xlsx(path: Path, sheets: dict[str, tuple[list[str], list[dict]]]) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    wb.remove(wb.active)
    for title, (columns, rows) in sheets.items():
        ws = wb.create_sheet(title)
        ws.append(columns)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in rows:
            ws.append([row.get(c) for c in columns])
        ws.freeze_panes = "A2"
        for idx, col in enumerate(columns, start=1):
            width = max([len(str(col))] + [len(str(r.get(col) or "")) for r in rows[:200]])
            ws.column_dimensions[ws.cell(row=1, column=idx).column_letter].width = min(60, max(10, width + 2))
    wb.save(path)
    return path


def export(
    db: Database,
    out_dir: Path,
    *,
    tender_name: str | None = None,
    tender_id: str | None = None,
    name_match: str = "contains",
    matched_only: bool = True,
    formats: Iterable[str] = ("csv", "xlsx"),
) -> list[Path]:
    """Export tenders (+ their attachments). With tender_name/tender_id only that tender is exported."""
    if tender_name or tender_id:
        rows = db.find_tenders_by_name(tender_name, name_match) if tender_name else []
        if tender_id:
            row = db.get_tender(tender_id)
            rows = [r for r in rows if r["tender_id"] == tender_id] if tender_name else ([row] if row else [])
        label = slugify(tender_name or tender_id, 40)
    else:
        rows = db.list_tenders(matched_only=matched_only)
        label = "matched" if matched_only else "all"

    tenders = _tender_rows(rows)
    attachments = _attachment_rows(db.list_attachments([r["tender_id"] for r in rows]))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    base = out_dir / f"tenders_{label}_{stamp}"
    paths: list[Path] = []
    formats = list(formats)
    if "csv" in formats:
        paths.append(write_csv(base.with_suffix(".csv"), TENDER_COLUMNS, tenders))
        paths.append(write_csv(out_dir / f"attachments_{label}_{stamp}.csv", ATTACHMENT_COLUMNS, attachments))
    if "xlsx" in formats:
        paths.append(write_xlsx(base.with_suffix(".xlsx"), {
            "Tenders": (TENDER_COLUMNS, tenders),
            "Attachments": (ATTACHMENT_COLUMNS, attachments),
        }))
    return paths
