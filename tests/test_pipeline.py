"""End-to-end pipeline tests on a fake transport, including single-tender (--tender-name) mode."""

from pathlib import Path

from conftest import FIXTURES, html_response, json_response, load_fixture, make_client

from etimad_monitor.exporter import export
from etimad_monitor.http import HttpResponse
from etimad_monitor.pipeline import Pipeline, RunOptions
from etimad_monitor.tender_name import TenderTarget

BASE = "https://tenders.etimad.sa"
LIST = "/Tender/AllSupplierTendersAsync"
ATTACH = "/Tender/GetAttachmentsViewComponent"
DATES = "/Tender/GetTenderDatesViewComponent"
REL = "/Tender/GetRelationsDetailsViewComponent"
DL = "/Tender/DownloadAttachment"


def _routes(download_html_for=None):
    pages = {1: load_fixture("listing_page_1.json"), 2: load_fixture("listing_page_2.json")}
    attachments_html = (FIXTURES / "attachments.html").read_text(encoding="utf-8")

    def listing(params):
        return json_response(BASE + LIST, pages.get(int(params["pageNumber"]), {"data": []}))

    def download(params):
        raise AssertionError("downloads go through full URLs")

    return {
        LIST: listing,
        ATTACH: html_response(BASE + ATTACH, attachments_html),
        DATES: html_response(BASE + DATES, "<div><p>آخر موعد لتقديم العروض</p><p>2026-12-31</p></div>"),
        REL: html_response(BASE + REL, "<div><p>النشاط: تقنية المعلومات</p></div>"),
        BASE + DL + "?file=spec1": HttpResponse(200, BASE + DL, {"content-type": "application/pdf",
                                                "content-disposition": 'attachment; filename="spec.pdf"'}, b"%PDF-1.4 spec"),
        BASE + DL + "?file=boq": HttpResponse(200, BASE + DL, {"content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}, b"PK boq"),
        BASE + DL + "?file=terms": html_response(BASE + DL, "<html>يجب شراء الكراسة</html>"),
    }


def _pipeline(settings, db, keyword_filter, routes=None):
    client, req = make_client(settings, routes or _routes())
    return Pipeline(client, db, settings, keyword_filter), req


def test_single_tender_by_name_end_to_end(settings, db, keyword_filter, tmp_path):
    pipeline, req = _pipeline(settings, db, keyword_filter)
    target = TenderTarget(name="منصة الذكاء الإصطناعي")  # different hamza form than the listing
    summary = pipeline.run(RunOptions(target=target))

    assert summary.status == "ok", summary.error
    assert summary.mode == "single"
    assert [s.tender.tender_id for s in summary.selected] == ["1001"]
    assert summary.selected[0].selected_by == "tender_name"
    assert summary.pages == 1  # stopped after the page containing the match
    assert summary.details_fetched == 1

    # DB carries the tender name through every table
    row = db.get_tender("1001")
    assert row["selected_by"] == "tender_name" and row["details_fetched_at"]
    assert row["match_stage"] == "details"
    assert db.get_details("1001")["dates"].startswith("آخر موعد")
    atts = {a["filename"]: a for a in db.list_attachments(["1001"])}
    assert atts["كراسة الشروط والمواصفات"]["status"] == "downloaded"
    assert atts["كراسة الشروط والمواصفات"]["tender_name"].startswith("توريد")
    assert atts["BOQ.xlsx"]["status"] == "downloaded"
    assert atts["الشروط"]["status"] == "needs_manual_action"
    assert atts["external"]["status"] == "blocked_host"
    assert Path(atts["كراسة الشروط والمواصفات"]["local_path"]).read_bytes() == b"%PDF-1.4 spec"
    assert "1001_" in atts["BOQ.xlsx"]["local_path"]
    assert not any("evil.example.com" in c[0] for c in req.calls)  # session never sent to other hosts

    logs = db.conn.execute("SELECT * FROM monitoring_logs WHERE tender_id = '1001'").fetchall()
    assert logs and any(l["tender_name"] for l in logs)
    run = db.conn.execute("SELECT * FROM runs").fetchone()
    assert run["status"] == "ok" and run["target"].startswith("name contains")

    # export by the same tender name -> only that tender
    paths = export(db, tmp_path / "exports", tender_name="منصة الذكاء الاصطناعي")
    csv_text = next(p for p in paths if p.name.startswith("tenders_")and p.suffix == ".csv").read_text(encoding="utf-8-sig")
    assert "1001" in csv_text and "1003" not in csv_text
    assert any(p.suffix == ".xlsx" for p in paths)


def test_single_tender_by_id_on_second_page(settings, db, keyword_filter):
    pipeline, _ = _pipeline(settings, db, keyword_filter)
    summary = pipeline.run(RunOptions(target=TenderTarget(tender_id="abc1005=="), download=False))
    assert [s.tender.tender_id for s in summary.selected] == ["1005"]
    assert summary.pages == 2


def test_single_tender_not_found(settings, db, keyword_filter):
    pipeline, _ = _pipeline(settings, db, keyword_filter)
    summary = pipeline.run(RunOptions(target=TenderTarget(name="غير موجودة"), download=False))
    assert summary.status == "not_found" and summary.exit_code == 3
    assert "no tender matched" in summary.warnings[-1]


def test_single_tender_exact_mode(settings, db, keyword_filter):
    pipeline, _ = _pipeline(settings, db, keyword_filter)
    summary = pipeline.run(RunOptions(target=TenderTarget(name="منصة الذكاء", mode="exact"), download=False))
    assert summary.status == "not_found"


def test_monitor_mode_keywords_dedup_and_ugr(settings, db, keyword_filter):
    pipeline, req = _pipeline(settings, db, keyword_filter)
    summary = pipeline.run(RunOptions(download=False))
    selected = {s.tender.tender_id for s in summary.selected}
    assert selected == {"1001", "1003", "1004", "1006"}  # AI/ML/chatbot; not maintenance/storage
    assert summary.details_fetched == 3  # UGR tender is flagged, not followed
    assert db.get_tender("1006")["needs_manual_review"] == 1
    assert db.get_tender("1002")["matched"] == 0

    # second run: details are not fetched again for already-processed tenders
    before = len(req.calls)
    summary2 = pipeline.run(RunOptions(download=False))
    assert summary2.details_fetched == 0
    assert len(req.calls) - before == 2  # only the two listing pages


def test_session_expiry_stops_run(settings, db, keyword_filter):
    routes = _routes()
    routes[LIST] = html_response("https://login.etimad.sa/Account/Login", "<form>login</form>")
    pipeline, req = _pipeline(settings, db, keyword_filter, routes)
    summary = pipeline.run(RunOptions())
    assert summary.status == "stopped" and summary.exit_code == 2
    assert len(req.calls) == 1
    assert db.conn.execute("SELECT status FROM runs").fetchone()["status"] == "stopped"


def test_detail_minimal_mode_when_listing_has_no_title(settings, db, keyword_filter):
    settings.data["details"]["filter_source"] = "detail_minimal"
    settings.data["details"]["minimal_component"] = "relations"
    routes = _routes()

    def listing(params):
        page = load_fixture("listing_page_1.json")
        for r in page["data"]:
            r.pop("tenderName")
        return json_response(BASE + LIST, page if int(params["pageNumber"]) == 1 else {"data": []})

    routes[LIST] = listing
    routes[REL] = lambda params: html_response(
        BASE + REL,
        "<p>منصة الذكاء الاصطناعي</p>" if params.get("tenderIdStr") == "abc1001==" else "<p>صيانة</p>",
    )
    pipeline, _ = _pipeline(settings, db, keyword_filter, routes)
    summary = pipeline.run(RunOptions(target=TenderTarget(name="منصة الذكاء الاصطناعي"), download=False))
    assert [s.tender.tender_id for s in summary.selected] == ["1001"]
    assert summary.selected[0].selected_by == "detail:relations"
    assert any("no tender title" in w for w in summary.warnings)
    # export by name still finds it through selected_query even without a stored title
    assert [r["tender_id"] for r in db.find_tenders_by_name("منصة الذكاء الاصطناعي")] == ["1001"]


def test_visitor_mode_server_search_public_details_no_downloads(settings, db, keyword_filter):
    """auth_mode=visitor: public listing with MultipleSearch, DetailsForVisitor page, attachments skipped."""
    settings.data["auth_mode"] = "visitor"
    settings.data["listing"]["search_param"] = "MultipleSearch"
    vlist = "/Tender/AllSupplierTendersForVisitorAsync"
    vdetail = "/Tender/DetailsForVisitor"

    def listing(params):
        assert params.get("MultipleSearch") == "منصة الذكاء الاصطناعي"
        page = load_fixture("listing_page_1.json")
        page["data"] = page["data"][:1]
        return json_response(BASE + vlist, page)

    routes = {vlist: listing,
              vdetail: lambda params: html_response(BASE + vdetail, f"<h1>اسم المنافسة</h1><p>{params['STenderId']}</p>")}
    pipeline, req = _pipeline(settings, db, keyword_filter, routes)
    summary = pipeline.run(RunOptions(target=TenderTarget(name="منصة الذكاء الاصطناعي")))

    assert summary.status == "ok", summary.error
    assert [s.tender.tender_id for s in summary.selected] == ["1001"]
    assert db.get_details("1001") == {"visitor_page": "اسم المنافسة\nabc1001=="}
    assert summary.downloads == {}
    assert [c[0].rsplit("/", 1)[-1] for c in req.calls] == ["AllSupplierTendersForVisitorAsync", "DetailsForVisitor"]


def test_db_browse_deadline_filters(db):
    from etimad_monitor.models import Tender

    for i, (deadline, agency, typ) in enumerate([("2026-12-09T09:59:00", "A", "شراء مباشر"),
                                                ("2026-12-20T10:00:00", "B", "منافسة عامة"),
                                                ("2026-11-01T10:00:00", "A", "منافسة عامة")]):
        db.upsert_listing(Tender(tender_id=str(i), tender_id_string=f"s{i}", tender_name=f"منافسة {i}", agency=agency,
                                 tender_type=typ, last_offer_date=deadline))
    rows, total = db.browse(open_only=True, now="2026-12-07T12:00:00")
    assert total == 2 and [r["tender_id"] for r in rows] == ["0", "1"]  # nearest deadline first
    rows, total = db.browse(tender_type="منافسة عامة", deadline_from="2026-12-10")
    assert [r["tender_id"] for r in rows] == ["1"]
    assert db.facets()["agency"][0] == {"value": "A", "count": 2}
