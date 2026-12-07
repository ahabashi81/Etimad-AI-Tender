"""Single-tender targeting: match a tender by its name (or id) across all stages."""

from __future__ import annotations

from dataclasses import dataclass

from etimad_monitor.models import Tender
from etimad_monitor.normalize import normalize_text

MATCH_MODES = ("contains", "exact")


@dataclass
class TenderTarget:
    """What the user asked to test on: ``--tender-name`` and/or ``--tender-id``."""

    name: str | None = None
    tender_id: str | None = None
    mode: str = "contains"

    def __post_init__(self):
        if self.mode not in MATCH_MODES:
            raise ValueError(f"name match mode must be one of {MATCH_MODES}")
        self.name = (self.name or "").strip() or None
        self.tender_id = (str(self.tender_id).strip() if self.tender_id is not None else "") or None

    @property
    def active(self) -> bool:
        return bool(self.name or self.tender_id)

    def describe(self) -> str:
        parts = []
        if self.name:
            parts.append(f"name {self.mode} '{self.name}'")
        if self.tender_id:
            parts.append(f"id '{self.tender_id}'")
        return " / ".join(parts) or "none"

    def matches_id(self, tender: Tender) -> bool:
        if not self.tender_id:
            return False
        return self.tender_id in {tender.tender_id, tender.tender_id_string, tender.reference_number}

    def matches_name_text(self, text: str | None) -> bool:
        if not self.name or not text:
            return False
        query = normalize_text(self.name)
        candidate = normalize_text(text)
        if self.mode == "exact":
            return query == candidate
        return query in candidate

    def matches(self, tender: Tender, *, include_details: bool = True) -> tuple[bool, str | None]:
        """Return (matched, how). ``how`` is ``tender_id`` / ``tender_name`` / ``detail:<component>``."""
        if self.matches_id(tender):
            return True, "tender_id"
        if self.matches_name_text(tender.tender_name):
            return True, "tender_name"
        if include_details and self.name and self.mode == "contains":
            for component, text in tender.detail_text.items():
                if self.matches_name_text(text):
                    return True, f"detail:{component}"
        return False, None
