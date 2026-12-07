"""Shared fixtures. All sample data here is SYNTHETIC (shaped like the observed fields), not real Etimad output."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from etimad_monitor.client import EtimadClient
from etimad_monitor.config import load_keywords, load_settings
from etimad_monitor.database import Database
from etimad_monitor.http import HttpResponse, RateLimiter
from etimad_monitor.keyword_filter import KeywordFilter

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def settings(tmp_path):
    """Session-mode settings (supplier endpoints, local name filtering). Visitor tests override auth_mode."""
    return load_settings(
        overrides={
            "auth_mode": "session",
            "listing": {"search_param": None, "page_size": 6},
            "paths": {
                "db_path": str(tmp_path / "etimad.db"),
                "raw_dir": str(tmp_path / "raw"),
                "downloads_dir": str(tmp_path / "downloads"),
                "exports_dir": str(tmp_path / "exports"),
                "logs_dir": str(tmp_path / "logs"),
                "storage_state": str(tmp_path / "state.json"),
            },
            "limits": {"request_delay_min_seconds": 0, "request_delay_max_seconds": 0, "retry_backoff_seconds": [0]},
        }
    )


@pytest.fixture
def keyword_filter():
    return KeywordFilter.from_config(load_keywords())


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "etimad.db")
    yield database
    database.close()


def json_response(url: str, payload, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, url=url, headers={"content-type": "application/json; charset=utf-8"},
                        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def html_response(url: str, html: str, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, url=url, headers={"content-type": "text/html; charset=utf-8"},
                        body=html.encode("utf-8"))


class FakeRequester:
    """Routes by URL path. ``routes[path]`` is a callable(params) -> HttpResponse or an HttpResponse."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.calls: list[tuple[str, dict, dict]] = []

    def get(self, url, params=None, headers=None, follow_redirects=True, timeout_seconds=60):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        path = urlsplit(url).path
        route = self.routes.get(path) or self.routes.get(url)
        if route is None:
            return HttpResponse(status=404, url=url, headers={"content-type": "text/plain"}, body=b"not found")
        return route(params or {}) if callable(route) else route


def make_client(settings, routes) -> tuple[EtimadClient, FakeRequester]:
    req = FakeRequester(routes)
    client = EtimadClient(req, settings, rate_limiter=RateLimiter(0, 0, sleep=lambda s: None), sleep=lambda s: None,
                          clock_ms=lambda: 1700000000000)
    return client, req


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))
