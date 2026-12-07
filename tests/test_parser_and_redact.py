import json

from conftest import FIXTURES, load_fixture

from etimad_monitor.attachments import filename_from_content_disposition, safe_filename
from etimad_monitor.parser import html_to_text, parse_attachments_html, parse_listing
from etimad_monitor.redact import MASK, redact_headers, redact_json, redact_text, redact_url


def _parse(payload, settings):
    return parse_listing(
        payload,
        field_map=settings.section("field_map"),
        envelope_keys=settings.get("listing.envelope_keys"),
        total_count_keys=settings.get("listing.total_count_keys"),
        page_count_keys=settings.get("listing.page_count_keys"),
    )


def test_parse_listing_envelope(settings):
    page = _parse(load_fixture("listing_page_1.json"), settings)
    assert len(page.tenders) == 3
    assert page.total_count == 9
    t = page.tenders[0]
    assert t.tender_id == "1001" and t.tender_id_string == "abc1001=="
    assert t.tender_name.startswith("توريد")
    assert t.branch_name == "الفرع الرئيسي"
    assert t.is_ugr is False
    assert "tenderName" in page.record_keys


def test_parse_listing_bare_array_and_case_insensitive_keys(settings):
    payload = [{"TENDERID": 5, "TenderIdString": "x5", "BranchName": "B"}]
    page = _parse(json.dumps(payload), settings)
    assert page.tenders[0].tender_id == "5"
    assert page.tenders[0].tender_name is None  # title field absent -> None, not a crash
    assert page.total_count is None


def test_parse_listing_ugr(settings):
    page = _parse(load_fixture("listing_page_2.json"), settings)
    ugr = page.tenders[2]
    assert ugr.is_ugr and ugr.external_url.startswith("https://ugrp")


def test_attachment_links_from_html():
    html = (FIXTURES / "attachments.html").read_text(encoding="utf-8")
    links = parse_attachments_html(html, "https://tenders.etimad.sa")
    urls = [l.url for l in links]
    assert "https://tenders.etimad.sa/Tender/DownloadAttachment?file=spec1" in urls
    assert "https://tenders.etimad.sa/Tender/DownloadAttachment?file=boq" in urls
    assert "https://tenders.etimad.sa/Tender/DownloadAttachment?file=terms" in urls
    assert not any(u.startswith("javascript") for u in urls)
    assert links[0].name == "كراسة الشروط والمواصفات"


def test_html_to_text_strips_scripts():
    text = html_to_text("<div><script>var a=1;</script><p>تاريخ الإغلاق</p><p>2026-12-31</p></div>")
    assert text.splitlines() == ["تاريخ الإغلاق", "2026-12-31"]


def test_redaction():
    html = '<input name="__RequestVerificationToken" type="hidden" value="SECRET" />'
    assert "SECRET" not in redact_text(html)
    html2 = '<input value="SECRET2" type="hidden" name="__RequestVerificationToken">'
    assert "SECRET2" not in redact_text(html2)
    assert "abc" not in redact_text("Cookie: .AspNetCore.Cookies=abc; other=1")
    assert "tok" not in redact_text("Authorization: Bearer tok.en.value")
    headers = redact_headers({"Cookie": "a=b", "Content-Type": "text/html", "Set-Cookie": "x=y"})
    assert headers["Cookie"] == MASK and headers["Set-Cookie"] == MASK and headers["Content-Type"] == "text/html"
    assert "s3cr3t" not in redact_url("https://x.etimad.sa/a?access_token=s3cr3t&page=2")
    assert "page=2" in redact_url("https://x.etimad.sa/a?access_token=s3cr3t&page=2")
    data = redact_json({"tenderId": 1, "branchName": "b", "contactEmail": "a@b.c", "nested": [{"sessionId": "zz"}]})
    assert data["tenderId"] == 1 and data["branchName"] == "b"
    assert data["contactEmail"] == MASK and data["nested"][0]["sessionId"] == MASK


def test_content_disposition_and_safe_names():
    assert filename_from_content_disposition('attachment; filename="spec.pdf"') == "spec.pdf"
    assert filename_from_content_disposition("attachment; filename*=UTF-8''%D9%83%D8%B1%D8%A7%D8%B3%D8%A9.pdf") == "كراسة.pdf"
    assert filename_from_content_disposition("") is None
    assert safe_filename('a/b:c*?.pdf') == "a_b_c__.pdf"
