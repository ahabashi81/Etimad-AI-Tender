"""Plain data objects shared between layers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Tender:
    tender_id: str
    tender_id_string: str | None = None
    tender_name: str | None = None
    reference_number: str | None = None
    agency: str | None = None
    branch_name: str | None = None
    status_id: str | None = None
    publish_date: str | None = None
    last_offer_date: str | None = None
    activity: str | None = None
    tender_type: str | None = None
    booklet_price: str | None = None
    last_enquiries_date: str | None = None
    is_ugr: bool = False
    external_url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)
    # component name -> plain text extracted from the View Component HTML
    detail_text: dict[str, str] = field(default_factory=dict, repr=False)

    def searchable_fields(self) -> dict[str, str]:
        """Field name -> text used by the keyword filter and the name matcher."""
        fields = {
            "tender_name": self.tender_name or "",
            "agency": self.agency or "",
            "branch_name": self.branch_name or "",
            "activity": self.activity or "",
        }
        for name, text in self.detail_text.items():
            fields[f"detail:{name}"] = text or ""
        return {k: v for k, v in fields.items() if v}


@dataclass
class KeywordHit:
    term: str
    field: str
    weight: float
    category: str | None = None


@dataclass
class MatchResult:
    matched: bool
    score: float
    hits: list[KeywordHit] = field(default_factory=list)

    @property
    def terms(self) -> list[str]:
        seen: list[str] = []
        for h in self.hits:
            if h.term not in seen:
                seen.append(h.term)
        return seen


@dataclass
class AttachmentLink:
    name: str
    url: str


@dataclass
class ListingPage:
    page_number: int
    tenders: list[Tender]
    total_count: int | None = None
    page_count: int | None = None
    record_keys: list[str] = field(default_factory=list)
