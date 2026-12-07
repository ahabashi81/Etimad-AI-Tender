"""Arabic/English keyword filter driven by config/keywords.json."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from etimad_monitor.models import KeywordHit, MatchResult, Tender
from etimad_monitor.normalize import normalize_text

# Attached Arabic clitics allowed before a token: و ف ب ك ل + ال combinations.
_AR_PREFIX = r"(?:وبال|وال|بال|فال|كال|لل|ال|و|ف|ب|ك|ل)?"
_ARABIC_LETTER = re.compile("[؀-ۿ]")


def _strip_article(token: str) -> str:
    if token.startswith("ال") and len(token) - 2 >= 3:
        return token[2:]
    return token


@dataclass
class KeywordRule:
    term: str
    weight: float = 1.0
    match: str = "word"  # word | substring
    lang: str | None = None
    category: str | None = None
    exclude: list[str] = field(default_factory=list)
    pattern: re.Pattern[str] = field(init=False, repr=False)
    _exclude_norm: list[str] = field(init=False, repr=False)

    def __post_init__(self):
        norm = normalize_text(self.term)
        if not norm:
            raise ValueError("empty keyword term")
        self._exclude_norm = [normalize_text(e) for e in self.exclude if normalize_text(e)]
        if self.match == "substring":
            self.pattern = re.compile(re.escape(norm))
            return
        parts = []
        for token in norm.split(" "):
            if _ARABIC_LETTER.search(token):
                parts.append(_AR_PREFIX + re.escape(_strip_article(token)))
            else:
                parts.append(re.escape(token))
        # \w is Unicode-aware, so boundaries work for Arabic too.
        self.pattern = re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)")

    def search(self, normalized_text: str) -> bool:
        if not self.pattern.search(normalized_text):
            return False
        return not any(ex in normalized_text for ex in self._exclude_norm)


class KeywordFilter:
    def __init__(self, rules: list[KeywordRule], min_score: float = 1.0):
        self.rules = rules
        self.min_score = float(min_score)

    @classmethod
    def from_config(cls, data: dict[str, Any]) -> "KeywordFilter":
        rules = []
        for item in data.get("keywords", []):
            if isinstance(item, str):
                item = {"term": item}
            rules.append(
                KeywordRule(
                    term=item["term"],
                    weight=float(item.get("weight", 1)),
                    match=item.get("match", "word"),
                    lang=item.get("lang"),
                    category=item.get("category"),
                    exclude=list(item.get("exclude", [])),
                )
            )
        return cls(rules, min_score=data.get("min_score", 1))

    def match_fields(self, fields: dict[str, str]) -> MatchResult:
        normalized = {name: normalize_text(text) for name, text in fields.items() if text}
        hits: list[KeywordHit] = []
        score = 0.0
        for rule in self.rules:
            for name, text in normalized.items():
                if rule.search(text):
                    hits.append(KeywordHit(term=rule.term, field=name, weight=rule.weight, category=rule.category))
                    score += rule.weight  # each keyword counts once, at its first matching field
                    break
        return MatchResult(matched=bool(hits) and score >= self.min_score, score=score, hits=hits)

    def match_tender(self, tender: Tender) -> MatchResult:
        return self.match_fields(tender.searchable_fields())

    def match_text(self, text: str) -> MatchResult:
        return self.match_fields({"text": text})
