"""Manual login and reuse of the saved browser session (storage_state).

The program never types, reads or stores your username/password. You log in
yourself in a visible browser window (including CAPTCHA and MFA); afterwards
only Playwright's storage_state (cookies/localStorage) is saved locally under
.session/, which is git-ignored.
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from etimad_monitor.config import Settings
from etimad_monitor.http import host_of

log = logging.getLogger("etimad")


class NoSessionError(RuntimeError):
    pass


def _launch(p, settings: Settings, headless: bool):
    kwargs = {"headless": headless}
    channel = settings.get("browser.channel")
    if channel:
        kwargs["channel"] = channel  # e.g. "chrome" or "msedge" to use the installed browser
    return p.chromium.launch(**kwargs)


def interactive_login(settings: Settings, wait_for_user: Callable[[str], str] = input) -> Path:
    """Open a visible browser on the Etimad login page and save the session after the user logs in."""
    from playwright.sync_api import sync_playwright

    storage_path = settings.path("storage_state")
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    login_url = settings.get("endpoints.login_url")
    with sync_playwright() as p:
        browser = _launch(p, settings, headless=False)
        context = browser.new_context(locale="ar-SA")
        page = context.new_page()
        page.goto(login_url)
        print("\n" + "=" * 70)
        print("سجّل الدخول يدويًا في نافذة المتصفح (اسم المستخدم، كلمة المرور، CAPTCHA، MFA).")
        print("Log in manually in the browser window (credentials, CAPTCHA, MFA).")
        print("بعد أن تظهر لك صفحة المنافسات اضغط Enter هنا. / Press Enter here when you see the tenders page.")
        print("=" * 70)
        wait_for_user("> ")
        if host_of(page.url) == settings.login_host.lower():
            browser.close()
            raise NoSessionError("Still on the login page; session not saved. Run `login` again.")
        # Visit the tenders host once so its cookies exist in the context.
        try:
            page.goto(settings.base_url + "/", wait_until="domcontentloaded")
        except Exception as exc:  # pragma: no cover - network dependent
            log.warning("could not open %s after login: %s", settings.base_url, exc, extra={"stage": "login"})
        context.storage_state(path=str(storage_path))
        browser.close()
    try:
        os.chmod(storage_path, 0o600)
    except OSError:  # pragma: no cover - Windows ignores most modes
        pass
    log.info("session saved to %s (git-ignored, never logged)", storage_path, extra={"stage": "login"})
    return storage_path


@contextmanager
def authenticated_context(settings: Settings, headless: bool | None = None) -> Iterator[object]:
    """Yield a Playwright BrowserContext.

    auth_mode=visitor: a fresh context with no login (public endpoints only).
    auth_mode=session: loaded from the saved storage_state.
    """
    from playwright.sync_api import sync_playwright

    session = settings.auth_mode == "session"
    storage_path = settings.path("storage_state")
    if session and not storage_path.exists():
        raise NoSessionError(f"No saved session at {storage_path}. Run: python -m etimad_monitor login")
    headless = settings.get("browser.headless", True) if headless is None else headless
    with sync_playwright() as p:
        browser = _launch(p, settings, headless=headless)
        kwargs = {"locale": "ar-SA"}
        if session:
            kwargs["storage_state"] = str(storage_path)
        context = browser.new_context(**kwargs)
        try:
            yield context
            if session:  # persist refreshed cookies (sliding expiration) for the next run
                context.storage_state(path=str(storage_path))
        finally:
            browser.close()
