"""Turn raw JSON/HTML into model objects. No network code here."""

from __future__ import annotations

import json
import re
from html import unescape
from html.parser import HTMLParser
from typing import Any, Iterable
from urllib.parse import urljoin

from etimad_monitor.models import AttachmentLink, ListingPage, Tender


class ParseError(ValueError):
    pass


# ---------------------------------------------------------------- listing JSON
def _lookup(record: dict[str, Any], key: str) -> Any:
    """Case-insensitive lookup with dotted-path support."""
    node: Any = record
    for part in key.split("."):
        if not isinstance(node, dict):
            return None
        if part in node:
            node = node[part]
            continue
        lowered = {k.lower(): k for k in node if isinstance(k, str)}
        real = lowered.get(part.lower())
        if real is None:
            return None
        node = node[real]
    return node


def extract_field(record: dict[str, Any], candidates: Iterable[str]) -> Any:
    for key in candidates or []:
        value = _lookup(record, key)
        if value not in (None, ""):
            return value
    return None


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("true", "1", "yes")


def find_records(payload: Any, envelope_keys: Iterable[str]) -> list[dict[str, Any]]:
    """Locate the list of tender records whether the payload is a bare array or an envelope."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for key in envelope_keys:
            value = _lookup(payload, key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
            if isinstance(value, dict):  # nested envelope e.g. {"data": {"items": [...]}}
                nested = find_records(value, envelope_keys)
                if nested:
                    return nested
        # Fallback: the first list of dicts found at the top level.
        for value in payload.values():
            if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
                return value
        return []
    raise ParseError(f"Unexpected listing payload type: {type(payload).__name__}")


def _find_int(payload: Any, keys: Iterable[str]) -> int | None:
    if not isinstance(payload, dict):
        return None
    for key in keys:
        value = _lookup(payload, key)
        if value is None:
            for nested in payload.values():
                if isinstance(nested, dict):
                    value = _lookup(nested, key)
                    if value is not None:
                        break
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


def record_to_tender(record: dict[str, Any], field_map: dict[str, list[str]]) -> Tender | None:
    tender_id = _as_str(extract_field(record, field_map.get("tender_id", ["tenderId"])))
    id_string = _as_str(extract_field(record, field_map.get("tender_id_string", ["tenderIdString"])))
    if not tender_id and not id_string:
        return None
    return Tender(
        tender_id=tender_id or id_string,  # type: ignore[arg-type]
        tender_id_string=id_string,
        tender_name=_as_str(extract_field(record, field_map.get("tender_name", []))),
        reference_number=_as_str(extract_field(record, field_map.get("reference_number", []))),
        agency=_as_str(extract_field(record, field_map.get("agency", []))),
        branch_name=_as_str(extract_field(record, field_map.get("branch_name", []))),
        status_id=_as_str(extract_field(record, field_map.get("status_id", []))),
        publish_date=_as_str(extract_field(record, field_map.get("publish_date", []))),
        last_offer_date=_as_str(extract_field(record, field_map.get("last_offer_date", []))),
        activity=_as_str(extract_field(record, field_map.get("activity", []))),
        tender_type=_as_str(extract_field(record, field_map.get("tender_type", []))),
        booklet_price=_as_str(extract_field(record, field_map.get("booklet_price", []))),
        last_enquiries_date=_as_str(extract_field(record, field_map.get("last_enquiries_date", []))),
        is_ugr=_as_bool(extract_field(record, field_map.get("is_ugr", [])) or False),
        external_url=_as_str(extract_field(record, field_map.get("external_url", []))),
        raw=record,
    )


def parse_listing(
    payload: str | bytes | dict | list,
    *,
    field_map: dict[str, list[str]],
    envelope_keys: Iterable[str] = (),
    total_count_keys: Iterable[str] = (),
    page_count_keys: Iterable[str] = (),
    page_number: int = 1,
) -> ListingPage:
    if isinstance(payload, (bytes, str)):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise ParseError(f"Listing is not valid JSON: {exc}") from exc
    records = find_records(payload, list(envelope_keys))
    tenders = [t for t in (record_to_tender(r, field_map) for r in records) if t is not None]
    keys: list[str] = []
    for r in records:
        for k in r:
            if k not in keys:
                keys.append(k)
    return ListingPage(
        page_number=page_number,
        tenders=tenders,
        total_count=_find_int(payload, total_count_keys),
        page_count=_find_int(payload, page_count_keys),
        record_keys=keys,
    )


# --------------------------------------------------------------------- HTML
class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "template"}
    _BLOCK = {"p", "div", "br", "li", "tr", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "section", "label", "span"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1

    def handle_data(self, data):
        if not self._skip_depth:
            self.parts.append(data)


def html_to_text(html: str | None) -> str:
    if not html:
        return ""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in "".join(parser.parts).split("\n")]
    return "\n".join(line for line in lines if line)


_JS_URL_PATTERNS = [
    re.compile(r"(?:window\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
    re.compile(r"window\.open\(\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
    re.compile(r"location\.(?:assign|replace)\(\s*['\"]([^'\"]+)['\"]", re.IGNORECASE),
]


class _LinkExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str, str]] = []  # (href, text, title)
        self._current: dict[str, Any] | None = None

    def handle_starttag(self, tag, attrs):
        attrs_d = {k.lower(): (v or "") for k, v in attrs}
        candidates = []
        for key in ("href", "data-url", "data-href", "data-download-url"):
            if attrs_d.get(key):
                candidates.append(attrs_d[key])
        onclick = attrs_d.get("onclick", "")
        for pat in _JS_URL_PATTERNS:
            candidates.extend(pat.findall(onclick))
        candidates = [c for c in candidates if c and not c.lower().startswith(("javascript:", "#", "mailto:", "tel:"))]
        if tag == "a" or candidates:
            self._current = {
                "tag": tag,
                "hrefs": candidates,
                "text": [],
                "title": attrs_d.get("title") or attrs_d.get("download") or attrs_d.get("aria-label") or "",
            }
            if tag in ("input", "img", "area"):  # void elements have no text/end tag
                self._flush()

    def handle_data(self, data):
        if self._current is not None:
            self._current["text"].append(data)

    def handle_endtag(self, tag):
        if self._current is not None and tag == self._current["tag"]:
            self._flush()

    def _flush(self):
        cur, self._current = self._current, None
        if not cur:
            return
        text = re.sub(r"\s+", " ", "".join(cur["text"])).strip()
        for href in cur["hrefs"]:
            self.links.append((href, text, cur["title"]))


def parse_attachments_html(html: str, base_url: str) -> list[AttachmentLink]:
    """Extract attachment links from GetAttachmentsViewComponent HTML.

    UNVERIFIED: the real markup was not observed. We collect <a href>, data-url
    attributes and JS redirects in onclick / <script>, then de-duplicate.
    """
    parser = _LinkExtractor()
    parser.feed(html or "")
    parser.close()
    found: list[tuple[str, str]] = [(href, text or title) for href, text, title in parser.links]
    for pat in _JS_URL_PATTERNS:
        for href in pat.findall(html or ""):
            found.append((href, ""))

    links: list[AttachmentLink] = []
    seen: set[str] = set()
    for href, label in found:
        absolute = urljoin(base_url.rstrip("/") + "/", href.strip())
        if absolute in seen:
            continue
        seen.add(absolute)
        name = label.strip() or absolute.rstrip("/").rsplit("/", 1)[-1].split("?")[0] or "attachment"
        links.append(AttachmentLink(name=name, url=absolute))
    return links


# ------------------------------------------------------- public details page
_ITEM_RE = r"""etd-item-title["'][^>]*>\s*{label}\s*</div>\s*<div[^>]*etd-item-info[^>]*>(.*?)</div>"""
_PURPOSE_FULL_RE = re.compile(r"""<span[^>]*id=["']purposeSpan["'][^>]*>(.*?)</span>""", re.S)
_READ_TOGGLE_RE = re.compile(r"""<i[^>]*class=["']read(?:More|Less)["'][^>]*>.*?</i>""", re.S)


def _one_line(html: str) -> str:
    return re.sub(r"\s+", " ", html_to_text(_READ_TOGGLE_RE.sub("", html))).strip()


_ANY_ITEM_RE = re.compile(
    r"""etd-item-title["'][^>]*>\s*(.*?)\s*</div>\s*<div[^>]*etd-item-info[^>]*>(.*?)</div>""", re.S)
# Labels seen on DetailsForVisitor (verified 2026-12-08) -> stable keys.
VISITOR_FIELDS = {
    "اسم المنافسة": "name",
    "رقم المنافسة": "tender_number",
    "الرقم المرجعي": "reference_number",
    "الغرض من المنافسة": "purpose",
    "قيمة وثائق المنافسة": "booklet_price",
    "حالة المنافسة": "status",
    "مدة العقد": "contract_duration",
    "هل التأمين من متطلبات المنافسة": "insurance_required",
    "نوع المنافسة": "tender_type",
    "الجهة الحكوميه": "agency",
    "طريقة تقديم العروض": "submission_method",
    "مطلوب ضمان الإبتدائي": "initial_guarantee",
    "عنوان الضمان الإبتدائى": "initial_guarantee_address",
    "الضمان النهائي": "final_guarantee",
}


def _label_key(label: str) -> str:
    from etimad_monitor.normalize import normalize_text

    return normalize_text(label)


_FIELD_BY_LABEL = {_label_key(k): v for k, v in VISITOR_FIELDS.items()}


def parse_visitor_summary(html: str | None) -> dict[str, Any] | None:
    """Fields of DetailsForVisitor (verified markup): full name, full «الغرض من المنافسة», guarantees...

    The page shows a short purpose plus a hidden full one (``#purposeSpan``) behind «عرض المزيد».
    Returns None when the page is not a details page (for example the login page).
    Every label/value pair is also returned, in page order, under ``fields``.
    """
    if not html or "etd-item-title" not in html:
        return None
    html = unescape(html)  # Etimad sends Arabic text as numeric character references
    out: dict[str, Any] = {}
    fields: list[list[str]] = []
    for m in _ANY_ITEM_RE.finditer(html):
        label = _one_line(m.group(1))
        key = _FIELD_BY_LABEL.get(_label_key(label))
        if key == "purpose" or not label:
            continue
        value = _one_line(m.group(2))
        fields.append([label, value])
        if key and value and key not in out:
            out[key] = value
    full = _PURPOSE_FULL_RE.search(html)
    if not full:
        full = re.search(_ITEM_RE.format(label="الغرض من المنافسة"), html, re.S)
    if full:
        out["purpose"] = _one_line(full.group(1))
    if not out:
        return None
    out["fields"] = fields
    return out
