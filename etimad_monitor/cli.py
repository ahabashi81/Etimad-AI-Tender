"""Command line interface.

    python -m etimad_monitor login
    python -m etimad_monitor discover [--tender-name NAME]
    python -m etimad_monitor capture
    python -m etimad_monitor run [--tender-name NAME | --tender-id ID] [--export]
    python -m etimad_monitor export [--tender-name NAME]
    python -m etimad_monitor check-keywords "نص للتجربة"
"""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from etimad_monitor.config import load_keywords, load_settings
from etimad_monitor.logging_setup import setup_logging
from etimad_monitor.tender_name import MATCH_MODES, TenderTarget


def _add_target_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--tender-name", help="Target a single tender by its name (Arabic or English). "
                                         "Overrides settings.json tender_name.")
    p.add_argument("--tender-id", help="Target a single tender by tenderId / tenderIdString / reference number.")
    p.add_argument("--name-match", choices=MATCH_MODES, help="How --tender-name is compared (default: contains).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="etimad", description="Etimad AI Tender Monitoring")
    parser.add_argument("--config", help="Path to settings.json")
    parser.add_argument("--keywords", help="Path to keywords.json")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--browser-channel", choices=["chromium", "msedge", "chrome"],
                        help="Browser to launch. Use msedge/chrome on Windows to use the installed browser "
                             "(no `playwright install` needed). Overrides settings browser.channel.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("login", help="Open a browser, log in manually (CAPTCHA/MFA), save the session.")

    p = sub.add_parser("discover", help="Dump raw redacted responses (1 listing page + one tender's components).")
    _add_target_args(p)
    p.add_argument("--pages", type=int, default=1, help="Listing pages to dump (default 1, max 3).")

    p = sub.add_parser("capture", help="Record redacted network traffic while you browse manually.")
    p.add_argument("--url", help="Start URL (default: base_url)")

    p = sub.add_parser("run", help="Run one monitoring cycle (or a single-tender test with --tender-name).")
    _add_target_args(p)
    p.add_argument("--max-pages", type=int, help="Override the page cap for this run.")
    p.add_argument("--no-details", action="store_true", help="Do not fetch View Components.")
    p.add_argument("--no-download", action="store_true", help="Do not download attachments.")
    p.add_argument("--force", action="store_true", help="Refetch details even if fetched before.")
    p.add_argument("--all-pages", action="store_true",
                   help="Single-tender mode: keep paging after the first match (up to the cap).")
    p.add_argument("--export", action="store_true", help="Export results after the run.")
    p.add_argument("--headed", action="store_true", help="Show the browser window.")

    p = sub.add_parser("sync", help="Store the latest public tenders + one server search per keyword (no details).")
    p.add_argument("--pages", type=int, help="Latest-listing pages to fetch (default limits.sync_pages).")
    p.add_argument("--no-keywords", action="store_true", help="Skip the per-keyword server searches.")

    p = sub.add_parser("export", help="Export tenders + attachments to CSV/Excel.")
    _add_target_args(p)
    p.add_argument("--all", action="store_true", help="Export every tender seen, not only matched/selected ones.")
    p.add_argument("--format", choices=["csv", "xlsx", "both"], default=None)

    p = sub.add_parser("check-keywords", help="Test the keyword filter on a piece of text (offline).")
    p.add_argument("text")
    return parser


def _target(args, settings) -> TenderTarget:
    return TenderTarget(
        name=getattr(args, "tender_name", None) or settings.get("tender_name"),
        tender_id=getattr(args, "tender_id", None) or settings.get("tender_id"),
        mode=getattr(args, "name_match", None) or settings.get("name_match") or "contains",
    )


def _make_client(context, settings):
    from etimad_monitor.client import EtimadClient
    from etimad_monitor.http import PlaywrightRequester

    return EtimadClient(PlaywrightRequester(context), settings)


def main(argv: Sequence[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # Arabic on the Windows console
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    settings = load_settings(args.config)
    if args.browser_channel:
        settings.data.setdefault("browser", {})["channel"] = None if args.browser_channel == "chromium" else args.browser_channel
    logger = setup_logging(settings.path("logs_dir"), args.log_level)

    if args.command == "check-keywords":
        from etimad_monitor.keyword_filter import KeywordFilter

        result = KeywordFilter.from_config(load_keywords(args.keywords)).match_text(args.text)
        print(f"matched={result.matched} score={result.score}")
        for hit in result.hits:
            print(f"  - {hit.term} (weight {hit.weight}, {hit.category})")
        return 0

    if args.command == "login":
        from etimad_monitor.session import NoSessionError, interactive_login

        try:
            interactive_login(settings)
        except NoSessionError as exc:
            logger.error(str(exc), extra={"stage": "login"})
            return 2
        return 0

    from etimad_monitor.database import Database

    if args.command == "export":
        from etimad_monitor.exporter import export

        target = _target(args, settings)
        fmt = args.format or "both"
        formats = ["csv", "xlsx"] if fmt == "both" else [fmt]
        db = Database(settings.path("db_path"))
        try:
            paths = export(db, settings.path("exports_dir"), tender_name=target.name, tender_id=target.tender_id,
                           name_match=target.mode, matched_only=not args.all, formats=formats)
        finally:
            db.close()
        for path in paths:
            print(path)
        return 0

    from etimad_monitor.http import StopRunError
    from etimad_monitor.session import NoSessionError, authenticated_context

    try:
        if args.command == "discover":
            from etimad_monitor.discovery import run_discovery

            with authenticated_context(settings) as context:
                out = run_discovery(_make_client(context, settings), settings, settings.path("raw_dir"),
                                    target=_target(args, settings), pages=max(1, min(args.pages, 3)))
            print(out)
            return 0

        if args.command == "capture":
            from etimad_monitor.discovery import capture_network

            with authenticated_context(settings, headless=False) as context:
                out = capture_network(context, settings, settings.path("raw_dir"), start_url=args.url)
            print(out)
            return 0

        if args.command == "sync":
            from etimad_monitor.pipeline import RunOptions
            from etimad_monitor.service import run_monitor

            terms = [] if args.no_keywords else [k["term"] for k in load_keywords(args.keywords).get("keywords", [])
                                                 if isinstance(k, dict) and k.get("term")]
            summary = run_monitor(settings, RunOptions(
                max_pages=args.pages or int(settings.limit("sync_pages", 5)), fetch_details=False, download=False,
                search_terms=terms, pages_per_term=int(settings.limit("sync_pages_per_keyword", 1))), args.keywords)
            print(f"sync {summary.run_id}: {summary.status} | pages={summary.pages} tenders={summary.seen} "
                  f"keyword-matched={len(summary.selected)}")
            return summary.exit_code

        if args.command == "run":
            from etimad_monitor.exporter import export
            from etimad_monitor.keyword_filter import KeywordFilter
            from etimad_monitor.pipeline import Pipeline, RunOptions

            target = _target(args, settings)
            opts = RunOptions(target=target, max_pages=args.max_pages, fetch_details=not args.no_details,
                              download=not args.no_download, force=args.force, stop_on_first=not args.all_pages)
            db = Database(settings.path("db_path"))
            try:
                with authenticated_context(settings, headless=False if args.headed else None) as context:
                    pipeline = Pipeline(_make_client(context, settings), db, settings,
                                        KeywordFilter.from_config(load_keywords(args.keywords)))
                    summary = pipeline.run(opts)
                print(f"run {summary.run_id}: {summary.status} | mode={summary.mode} pages={summary.pages} "
                      f"seen={summary.seen} selected={len(summary.selected)} details={summary.details_fetched} "
                      f"downloads={summary.downloads}")
                for item in summary.selected:
                    print(f"  * [{item.tender.tender_id}] {item.tender.tender_name or '(no title in listing)'} "
                          f"<- {item.selected_by}")
                for w in summary.warnings:
                    print(f"  ! {w}")
                if args.export and summary.selected:
                    for path in export(db, settings.path("exports_dir"), tender_name=target.name,
                                       tender_id=target.tender_id if not target.name else None,
                                       name_match=target.mode, formats=settings.get("export.formats", ["csv", "xlsx"])):
                        print(path)
                return summary.exit_code
            finally:
                db.close()
    except NoSessionError as exc:
        logger.error(str(exc), extra={"stage": "session"})
        return 2
    except StopRunError as exc:
        logger.error("STOPPED: %s", exc, extra={"stage": "stop"})
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
