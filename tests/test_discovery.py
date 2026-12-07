import json

from conftest import FIXTURES, html_response, json_response, load_fixture, make_client

from etimad_monitor.discovery import run_discovery, summarize_json
from etimad_monitor.tender_name import TenderTarget

BASE = "https://tenders.etimad.sa"


def test_summarize_json_reports_shape():
    payload = load_fixture("listing_page_1.json")
    summary = summarize_json(payload, ["data"])
    assert summary["top_level_type"] == "object"
    assert "totalCount" in summary["top_level_keys"]
    assert summary["record_count"] == 3
    assert summary["record_fields"]["tenderId"]["types"] == ["int"]


def test_discovery_dumps_redacted_files(settings, tmp_path):
    attachments = (FIXTURES / "attachments.html").read_text(encoding="utf-8")
    page = load_fixture("listing_page_1.json")
    page["data"][0]["contactEmail"] = "someone@example.com"
    routes = {
        "/Tender/AllSupplierTendersAsync": json_response(BASE + "/Tender/AllSupplierTendersAsync", page),
        "/Tender/GetAttachmentsViewComponent": html_response(BASE + "/x", attachments),
    }
    for comp in ("GetTenderDatesViewComponent", "GetRelationsDetailsViewComponent", "GetQuantitiesTableViewComponent",
                 "GetTenderNewsViewComponent", "GetLocalContentDetailsViewComponent"):
        routes[f"/Tender/{comp}"] = html_response(BASE + "/x", f"<p>{comp}</p>")
    client, req = make_client(settings, routes)

    out = run_discovery(client, settings, tmp_path / "raw", target=TenderTarget(name="Machine Learning"))
    report = json.loads((out / "discovery_report.json").read_text(encoding="utf-8"))
    assert report["tender"]["tender_id"] == "1003"
    assert set(report["components"]) == {"dates", "relations", "quantities", "attachments", "news", "local_content"}
    assert len(report["attachment_links"]) >= 3

    dumped = "".join(p.read_text(encoding="utf-8") for p in out.iterdir() if p.is_file())
    assert "SECRET-CSRF-VALUE" not in dumped
    assert "someone@example.com" not in dumped
    assert len(req.calls) == 7  # 1 listing page + 6 components
