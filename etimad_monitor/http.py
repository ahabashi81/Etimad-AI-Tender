"""Transport abstraction, stop conditions and rate limiting.

Everything that talks to Etimad goes through a ``Requester``. In production that
is ``PlaywrightRequester`` (Playwright ``APIRequestContext`` of a logged-in
browser context, so the browser's own cookies are sent). Tests use a fake.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

from etimad_monitor.redact import redact_url


class EtimadError(Exception):
    """Base error."""


class StopRunError(EtimadError):
    """Conditions that must stop the run immediately with no retry."""


class SessionExpiredError(StopRunError):
    """401, redirect to the login host, or HTML where JSON was expected."""


class BlockedError(StopRunError):
    """403 / 429 / CAPTCHA or warning page."""


class NetworkError(EtimadError):
    """Transport-level failure (timeout, DNS, connection reset)."""


class UnexpectedResponseError(EtimadError):
    """Response we could not interpret (bad JSON, unexpected status)."""


@dataclass
class HttpResponse:
    status: int
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    @property
    def content_type(self) -> str:
        return self.header("content-type").split(";")[0].strip().lower()

    def header(self, name: str) -> str:
        name = name.lower()
        for k, v in self.headers.items():
            if k.lower() == name:
                return v
        return ""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class Requester(Protocol):
    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        follow_redirects: bool = True,
        timeout_seconds: float = 60,
    ) -> HttpResponse: ...


class PlaywrightRequester:
    """Adapter around ``BrowserContext.request`` (shares cookies with the browser)."""

    def __init__(self, context):
        self._request = context.request

    def get(self, url, params=None, headers=None, follow_redirects=True, timeout_seconds=60):
        from playwright.sync_api import Error as PlaywrightError

        clean_params = {k: (v if isinstance(v, (str, int, float, bool)) else str(v)) for k, v in (params or {}).items()}
        try:
            resp = self._request.get(
                url,
                params=clean_params or None,
                headers=headers or None,
                max_redirects=20 if follow_redirects else 0,
                timeout=timeout_seconds * 1000,
                fail_on_status_code=False,
            )
            body = resp.body()
            return HttpResponse(status=resp.status, url=resp.url, headers=dict(resp.headers), body=body)
        except PlaywrightError as exc:  # timeouts, DNS, connection resets
            raise NetworkError(f"{type(exc).__name__}: {exc} ({redact_url(url)})") from exc


class RateLimiter:
    """Random delay between consecutive requests (first request is not delayed)."""

    def __init__(self, min_seconds: float, max_seconds: float, sleep: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None):
        self.min_seconds = max(0.0, float(min_seconds))
        self.max_seconds = max(self.min_seconds, float(max_seconds))
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._last: float | None = None

    def wait(self) -> float:
        delay = 0.0
        if self._last is not None:
            target = self._rng.uniform(self.min_seconds, self.max_seconds)
            elapsed = time.monotonic() - self._last
            delay = max(0.0, target - elapsed)
            if delay:
                self._sleep(delay)
        self._last = time.monotonic()
        return delay


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def check_response(
    resp: HttpResponse,
    *,
    expect: str,
    login_host: str,
    captcha_markers: list[str] | None = None,
) -> None:
    """Raise a StopRunError for any condition the design says must halt the run.

    ``expect`` is one of ``json``, ``html``, ``binary``.
    """
    url = redact_url(resp.url)
    if resp.status == 401:
        raise SessionExpiredError(f"HTTP 401 from {url}")
    if resp.status in (403, 429):
        raise BlockedError(f"HTTP {resp.status} from {url}")
    if 300 <= resp.status < 400:
        location = resp.header("location")
        if login_host in location.lower() or "/account/login" in location.lower():
            raise SessionExpiredError(f"Redirected to login ({redact_url(location)})")
        raise UnexpectedResponseError(f"HTTP {resp.status} redirect to {redact_url(location)} (not followed)")
    if host_of(resp.url) == login_host.lower():
        raise SessionExpiredError(f"Ended on login host: {url}")

    is_html = resp.content_type in ("text/html", "application/xhtml+xml")
    if expect == "json" and is_html:
        raise SessionExpiredError(f"Expected JSON but got HTML from {url} (session probably expired)")
    if is_html and captcha_markers:
        lowered = resp.text.lower()
        for marker in captcha_markers:
            if marker.lower() in lowered:
                raise BlockedError(f"CAPTCHA/anti-bot marker '{marker}' found in response from {url}")
