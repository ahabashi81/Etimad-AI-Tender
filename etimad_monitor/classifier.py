"""Pluggable classifier interface. v1 = keywords only; an LLM classifier can be added later."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Protocol

from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.models import MatchResult, Tender


@dataclass
class Classification:
    category: str | None
    score: float
    reason: str
    matched_concepts: list[str] = field(default_factory=list)
    recommendation: str = "ignore"  # ignore | review | pursue


class Classifier(Protocol):
    def classify(self, tender: Tender, match: MatchResult | None = None) -> Classification: ...


class KeywordClassifier:
    def __init__(self, keyword_filter: KeywordFilter, review_score: float | None = None, pursue_score: float | None = None):
        self.filter = keyword_filter
        self.review_score = review_score if review_score is not None else keyword_filter.min_score
        self.pursue_score = pursue_score if pursue_score is not None else keyword_filter.min_score * 2

    def classify(self, tender: Tender, match: MatchResult | None = None) -> Classification:
        match = match or self.filter.match_tender(tender)
        if not match.hits:
            return Classification(category=None, score=0.0, reason="no keywords matched")
        categories = Counter()
        for hit in match.hits:
            categories[hit.category or "other"] += hit.weight
        category = categories.most_common(1)[0][0]
        if match.score >= self.pursue_score:
            recommendation = "pursue"
        elif match.score >= self.review_score:
            recommendation = "review"
        else:
            recommendation = "ignore"
        reason = "; ".join(f"{h.term} @ {h.field}" for h in match.hits)
        return Classification(
            category=category,
            score=match.score,
            reason=reason,
            matched_concepts=match.terms,
            recommendation=recommendation,
        )
