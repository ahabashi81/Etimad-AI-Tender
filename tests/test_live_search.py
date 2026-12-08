"""Live search on Etimad (fake transport): search stores nothing, save stores only the picked tenders."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import html_response, json_response, load_fixture, make_client
from fastapi.testclient import TestClient

from etimad_monitor.config import DEFAULT_SETTINGS_PATH, deep_merge, load_json
from etimad_monitor.live_search import LiveSearch, SearchInputError, build_search_params
from etimad_monitor.web.app import create_app

BASE = "https://tenders.etimad.sa"
VLIST = "/Tender/AllSupplierTendersForVisitorAsync"
VDETAIL = "/Tender/DetailsForVisitor"


def _routes(seen_params=None):
    def listing(params):
        if seen_params is not None:
            seen_params.append(dict(params))
        page = load_fixture("listing_page_1.json")
        page["totalCount"] = 30
        return json_response(BASE + VLIST, page)

    return {
        VLIST: listing,
        VDETAIL: lambda params: html_response(BASE + VDETAIL, f"<h1>تفاصيل</h1><p>{params['STenderId']}</p>"),
        "/Tender/GetAllAgenciesAsync": json_response(BASE, [{"agencyCode": "017009000021", "nameArabic": "مستشفى شرورة"}]),
        "/Tender/GetMainActivitiesAsync": json_response(BASE, [{"text": "التجارة", "value": "1"}]),
        "/Qualification/GetTenderTypes": json_response(BASE, [{"tenderTypeId": 2, "tenderTypeName": "شراء مباشر"}]),
        "/Tender/GetAreasAsync": json_response(BASE, [{"id": 1, "name": "منطقة الرياض"}]),
    }


def _live(settings, tmp_path, seen_params=None):
    """Runs each job on another thread, like the real BrowserWorker (SQLite must stay on the caller's thread)."""
    client, req = make_client(settings, _routes(seen_params))
    pool = ThreadPoolExecutor(max_workers=1)
    return LiveSearch(settings, lambda fn: pool.submit(fn, client).result(),
                      lookups_path=tmp_path / "lookups.json"), req


def test_build_params_maps_verified_names(settings):
    params = build_search_params(settings, {
        "q": " صيانة ", "agency_code": "017009000021", "activity_id": "3", "type_id": "2", "area_id": "1",
        "category": "2", "booklet_range": "0", "deadline_from": "2026-12-20", "deadline_to": "", "tender_number": None,
    }, page=2, page_size=12, clock_ms=lambda: 1)
    assert params == {
        "IsSearch": "true", "Sort": "SubmitionDate", "SortDirection": "DESC",
        "MultipleSearch": "صيانة", "AgencyCode": "017009000021", "TenderActivityId": "3", "TenderTypeId": "2",
        "TenderAreasIdString": "1", "TenderCategory": "2", "ConditionaBookletRange": "0",
        "FromLastOfferPresentationDateString": "2026-12-20", "PublishDateId": 5,
        "PageSize": 12, "pageNumber": 2, "_": 1,
    }


@pytest.mark.parametrize("filters,page,size", [
    ({"agency_code": "1; DROP"}, 1, 24),
    ({"deadline_from": "20/12/2026"}, 1, 24),
    ({"unknown": "x"}, 1, 24),
    ({}, 1, 50),
    ({}, 0, 24),
])
def test_build_params_rejects_bad_input(settings, filters, page, size):
    with pytest.raises(SearchInputError):
        build_search_params(settings, filters, page, size)


def test_search_does_not_store_and_save_stores_only_picked(settings, db, keyword_filter, tmp_path):
    settings.data["auth_mode"] = "visitor"
    seen = []
    live, req = _live(settings, tmp_path, seen)
    res = live.search({"q": "منصة"}, page=1, page_size=24)
    assert res["total"] == 30 and res["pages"] == 2
    assert seen[0]["MultipleSearch"] == "منصة"
    assert db.conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0] == 0  # search stores nothing

    out = live.save(db, keyword_filter, ["1001", "1002", "9999"], fetch_details=True)
    assert out.saved == ["1001", "1002"] and out.missing == ["9999"]
    assert out.details_fetched == ["1001", "1002"]
    assert db.conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0] == 2
    row = db.get_tender("1001")
    assert row["saved_at"] and row["selected_by"] == "manual" and row["details_fetched_at"]
    assert db.get_details("1001") == {"visitor_page": "تفاصيل\nabc1001=="}
    rows, total = db.browse(saved_only=True)
    assert total == 2

    assert db.unsave("1002") and not db.unsave("1002")
    assert db.saved_ids(["1001", "1002"]) == {"1001"}


def test_save_limits(settings, db, keyword_filter, tmp_path):
    live, _ = _live(settings, tmp_path)
    with pytest.raises(SearchInputError):
        live.save(db, keyword_filter, [])
    with pytest.raises(SearchInputError):
        live.save(db, keyword_filter, [str(i) for i in range(51)])


def test_lookups_normalized_and_cached(settings, tmp_path):
    live, req = _live(settings, tmp_path)
    data = live.lookups()
    assert data["agencies"] == [{"value": "017009000021", "label": "مستشفى شرورة"}]
    assert data["types"] == [{"value": "2", "label": "شراء مباشر"}]
    assert data["areas"][0]["label"] == "منطقة الرياض"
    assert any(o["value"] == "2" for o in data["categories"])
    calls = len(req.calls)
    live.lookups()
    assert len(req.calls) == calls  # served from data/lookups.json
    assert json.loads((tmp_path / "lookups.json").read_text(encoding="utf-8"))["data"]["activities"]


def test_web_live_search_and_save(tmp_path):
    cfg = deep_merge(load_json(DEFAULT_SETTINGS_PATH), {
        "paths": {"db_path": "data/etimad.db", "raw_dir": "data/raw", "downloads_dir": "downloads",
                  "exports_dir": "exports", "logs_dir": "logs", "storage_state": ".session/state.json"},
        "limits": {"request_delay_min_seconds": 0, "request_delay_max_seconds": 0, "retry_backoff_seconds": [0]},
    })
    (tmp_path / "config").mkdir()
    cfg_path = tmp_path / "config" / "settings.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    holder = {}

    def live_runner(fn):
        if "client" not in holder:
            from etimad_monitor.config import load_settings
            holder["client"], _ = make_client(load_settings(str(cfg_path)), _routes())
        return fn(holder["client"])

    client = TestClient(create_app(str(cfg_path), live_runner=live_runner))

    r = client.post("/api/live/search", json={"filters": {"q": "ذكاء"}, "page": 1, "page_size": 24})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 30 and not any(i["saved"] for i in body["items"])
    first = body["items"][0]
    assert first["etimad_url"].startswith(BASE + VDETAIL)
    # «ذكاء» (4 letters) is trusted as an Etimad description match when not visible in the card
    assert any(i["in_description"] for i in body["items"]) and not any(i["matched"] and i["in_description"] and "ذكاء" in (i["tender_name"] or "") for i in body["items"])
    assert client.post("/api/live/search", json={"filters": {"agency_code": "x"}}).status_code == 400

    r = client.post("/api/live/save", json={"tender_ids": [first["tender_id"]], "fetch_details": False})
    assert r.json()["saved"] == [first["tender_id"]]
    again = client.post("/api/live/search", json={"filters": {"q": "ذكاء"}}).json()
    assert again["items"][0]["saved"] is True

    saved = client.get("/api/browse", params={"saved_only": True, "open_only": False}).json()
    assert [i["tender_id"] for i in saved["items"]] == [first["tender_id"]]
    assert client.get("/api/live/lookups").json()["agencies"][0]["value"] == "017009000021"
    assert client.delete(f"/api/saved/{first['tender_id']}").json() == {"ok": True}
    assert client.delete(f"/api/saved/{first['tender_id']}").status_code == 404


def test_external_platform_results_without_the_search_text_are_hidden():
    from etimad_monitor.live_search import drop_unrelated_external
    from etimad_monitor.models import Tender

    tenders = [Tender("1", tender_name="تفعيل منصة بيم للتواصل المؤسسي", is_ugr=True),
               Tender("2", tender_name="منصة الذكاء الاصطناعي", is_ugr=True),
               Tender("3", tender_name="تطوير مشروع دينامو الاستثمار", is_ugr=False)]
    kept, hidden = drop_unrelated_external(tenders, "ذكاء اصطناعي")
    assert [t.tender_id for t in kept] == ["2", "3"] and hidden == 1  # non-UGRP results are Etimad's own matches
    assert drop_unrelated_external(tenders, "")[1] == 0


DETAILS_HTML = """<ul><li><div class="row"><div class="col-4 etd-item-title">
   اسم المنافسة
</div>
<div class="col-8 etd-item-info"><span>تطوير منصة الذكاء الاصطناعي للمرحلة الأولى كاملة</span></div></div></li>
<li><div class="row"><div class="col-4 etd-item-title">
   الغرض من المنافسة
</div>
<div class="col-8 etd-item-info">
  <span id="subPurposSapn" style="display:block">تسعى الوزارة<i class="readMore"> ...عرض المزيد...</i></span>
  <span id="purposeSpan" hidden="hidden" style="display:block">تسعى الوزارة إلى بناء منصة ذكاء اصطناعي متعددة الوكلاء (Agentic AI Platform)<i class="readLess"> ...عرض الأقل...</i></span>
</div></div></li></ul>"""


def test_parse_visitor_summary_reads_full_purpose():
    from etimad_monitor.parser import parse_visitor_summary

    out = parse_visitor_summary(DETAILS_HTML)
    assert out == {"name": "تطوير منصة الذكاء الاصطناعي للمرحلة الأولى كاملة",
                   "purpose": "تسعى الوزارة إلى بناء منصة ذكاء اصطناعي متعددة الوكلاء (Agentic AI Platform)"}
    assert parse_visitor_summary("<html><form>تسجيل الدخول</form></html>") is None
    # the real page sends Arabic as &#x...; references and single quotes on the «عرض المزيد/الأقل» toggles
    encoded = "".join(f"&#x{ord(c):X};" if ord(c) > 0x600 else c for c in DETAILS_HTML)
    encoded = encoded.replace('class="readMore"', "class='readMore'").replace('class="readLess"', "class='readLess'")
    assert parse_visitor_summary(encoded) == out


def test_web_summary_on_demand_and_stored_for_saved(tmp_path):
    cfg = deep_merge(load_json(DEFAULT_SETTINGS_PATH), {
        "paths": {"db_path": "data/etimad.db", "raw_dir": "data/raw", "downloads_dir": "downloads",
                  "exports_dir": "exports", "logs_dir": "logs", "storage_state": ".session/state.json"},
        "limits": {"request_delay_min_seconds": 0, "request_delay_max_seconds": 0, "retry_backoff_seconds": [0]},
    })
    (tmp_path / "config").mkdir()
    cfg_path = tmp_path / "config" / "settings.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    routes = _routes()
    detail_calls = []

    def detail(params):
        detail_calls.append(params["STenderId"])
        return html_response(BASE + VDETAIL, DETAILS_HTML)

    routes[VDETAIL] = detail
    holder = {}

    def live_runner(fn):
        if "client" not in holder:
            from etimad_monitor.config import load_settings
            holder["client"], _ = make_client(load_settings(str(cfg_path)), routes)
        return fn(holder["client"])

    client = TestClient(create_app(str(cfg_path), live_runner=live_runner))
    assert client.get("/api/live/summary/1001").status_code == 404  # not searched yet
    items = client.post("/api/live/search", json={"filters": {}}).json()["items"]
    local = next(i for i in items if not i["is_ugr"])
    assert local["purpose"] is None

    r = client.get(f"/api/live/summary/{local['tender_id']}").json()
    assert r["available"] and "Agentic AI Platform" in r["purpose"] and "عرض الأقل" not in r["purpose"]
    client.get(f"/api/live/summary/{local['tender_id']}")
    assert len(detail_calls) == 1  # cached

    # saving with details stores the purpose; the saved list and later searches return it
    client.post("/api/live/save", json={"tender_ids": [local["tender_id"]], "fetch_details": True})
    saved = client.get("/api/browse", params={"saved_only": True, "open_only": False}).json()["items"]
    assert saved[0]["purpose"].startswith("تسعى الوزارة") and saved[0]["full_name"].endswith("كاملة")
    again = client.post("/api/live/search", json={"filters": {}}).json()["items"]
    assert next(i for i in again if i["tender_id"] == local["tender_id"])["purpose"]
    # the saved list can be searched by purpose text
    assert client.get("/api/browse", params={"saved_only": True, "open_only": False, "q": "Agentic"}).json()["total"] == 1
