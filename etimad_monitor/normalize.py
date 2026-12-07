"""Text normalisation for Arabic/English matching."""

from __future__ import annotations

import re
import unicodedata

# Harakat, Quranic marks, superscript alef.
_DIACRITICS = re.compile("[ؐ-ًؚ-ٰٟۖ-ۭ]")
_TATWEEL = "ـ"
_ALEF_FORMS = re.compile("[آأإٱ]")  # آ أ إ ٱ -> ا
_SPACES = re.compile(r"\s+")
# Arabic-Indic and Eastern Arabic-Indic digits -> ASCII
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_arabic(text: str) -> str:
    text = _DIACRITICS.sub("", text)
    text = text.replace(_TATWEEL, "")
    text = _ALEF_FORMS.sub("ا", text)
    text = text.replace("ة", "ه")  # ة -> ه
    text = text.replace("ى", "ي")  # ى -> ي
    return text


def normalize_text(text: str | None) -> str:
    """Normalise for comparison: NFKC, Arabic folding, casefold, collapse spaces."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text))
    text = normalize_arabic(text)
    text = text.translate(_DIGITS)
    text = text.casefold()
    return _SPACES.sub(" ", text).strip()


def slugify(text: str | None, max_len: int = 60) -> str:
    """Filesystem-safe slug that keeps Arabic letters."""
    text = normalize_text(text)
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    return text[:max_len] or "tender"
