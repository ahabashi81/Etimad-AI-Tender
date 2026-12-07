"""High-level operations shared by the CLI and the web UI."""

from __future__ import annotations

from pathlib import Path

from etimad_monitor.config import Settings, load_keywords
from etimad_monitor.database import Database
from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.pipeline import Pipeline, RunOptions, RunSummary
from etimad_monitor.tender_name import TenderTarget


def _client(context, settings: Settings):
    from etimad_monitor.client import EtimadClient
    from etimad_monitor.http import PlaywrightRequester

    return EtimadClient(PlaywrightRequester(context), settings)


def run_monitor(settings: Settings, opts: RunOptions, keywords_path: str | None = None,
                headless: bool | None = None) -> RunSummary:
    """One monitoring run with the saved session. Raises NoSessionError if there is no session."""
    from etimad_monitor.session import authenticated_context

    db = Database(settings.path("db_path"))
    try:
        with authenticated_context(settings, headless=headless) as context:
            pipeline = Pipeline(_client(context, settings), db, settings,
                                KeywordFilter.from_config(load_keywords(keywords_path)))
            return pipeline.run(opts)
    finally:
        db.close()


def run_discover(settings: Settings, target: TenderTarget, pages: int = 1) -> Path:
    from etimad_monitor.discovery import run_discovery
    from etimad_monitor.session import authenticated_context

    with authenticated_context(settings) as context:
        return run_discovery(_client(context, settings), settings, settings.path("raw_dir"),
                             target=target, pages=max(1, min(pages, 3)))
