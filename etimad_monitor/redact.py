"""Remove cookies, tokens and credentials from anything we log or save to disk."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

MASK = "***REDACTED***"

SENSITIVE_HEADERS = {
    "cookie",
    "set-cookie",
    "authorization",
    "proxy-authorization",
    "requestverificationtoken",
    "x-csrf-token",
    "x-xsrf-token",
    "x-requestverificationtoken",
}

_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|token|secret|cookie|session_?id|authorization|^otp$|csrf|xsrf|api[_-]?key|national_?id|iqama|mobile|phone|e-?mail)",
    re.IGNORECASE,
)

_TEXT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # <input name="__RequestVerificationToken" ... value="...">  (any attribute order)
    (
        re.compile(
            r"(<input[^>]*__RequestVerificationToken[^>]*value\s*=\s*[\"'])([^\"']*)([\"'])",
            re.IGNORECASE,
        ),
        r"\1" + MASK + r"\3",
    ),
    (
        re.compile(
            r"(<input[^>]*value\s*=\s*[\"'])([^\"']*)([\"'][^>]*__RequestVerificationToken)",
            re.IGNORECASE,
        ),
        r"\1" + MASK + r"\3",
    ),
    # ASP.NET / generic cookies written as name=value
    (re.compile(r"(\.AspNetCore\.[\w.\-]+=)[^;\s\"']+", re.IGNORECASE), r"\1" + MASK),
    (re.compile(r"(\b(?:ASP\.NET_SessionId|\.ASPXAUTH|idsrv[\w.]*)=)[^;\s\"']+", re.IGNORECASE), r"\1" + MASK),
    # Bearer tokens and JWTs
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE), r"\1" + MASK),
    (re.compile(r"eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), MASK),
    # Header lines in copied cURL / raw dumps
    (re.compile(r"((?:^|\n|\\n|-H\s*['\"])\s*(?:cookie|authorization)\s*:\s*)[^\n'\"]+", re.IGNORECASE), r"\1" + MASK),
    # JSON-ish "token": "..." pairs
    (
        re.compile(
            r"([\"'](?:[\w\-]*(?:token|password|secret|cookie|session)[\w\-]*)[\"']\s*:\s*[\"'])([^\"']*)([\"'])",
            re.IGNORECASE,
        ),
        r"\1" + MASK + r"\3",
    ),
]


def redact_text(text: str | None) -> str:
    if not text:
        return text or ""
    for pattern, repl in _TEXT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def redact_headers(headers: dict[str, Any] | None) -> dict[str, Any]:
    if not headers:
        return {}
    return {
        k: (MASK if k.lower() in SENSITIVE_HEADERS else redact_text(str(v)))
        for k, v in headers.items()
    }


def redact_url(url: str | None) -> str:
    if not url:
        return url or ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return redact_text(url)
    if not parts.query:
        return url
    query = [
        (k, MASK if _SENSITIVE_KEY_RE.search(k) else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(query, safe="*")))


def redact_json(obj: Any) -> Any:
    """Recursively mask values whose key looks sensitive."""
    if isinstance(obj, dict):
        return {
            k: (MASK if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k) and v not in (None, "") else redact_json(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact_json(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs secrets from every record before it is emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            return True
        record.msg = redact_text(message)
        record.args = ()
        return True
