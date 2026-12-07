import pytest
from conftest import html_response, json_response, load_fixture, make_client

from etimad_monitor.http import (
    BlockedError,
    HttpResponse,
    NetworkError,
    SessionExpiredError,
    UnexpectedResponseError,
)

LIST = "/Tender/AllSupplierTendersAsync"
BASE = "https://tenders.etimad.sa"


def _pages():
    pages = {1: load_fixture("listing_page_1.json"), 2: load_fixture("listing_page_2.json")}
    return lambda params: json_response(BASE + LIST, pages.get(int(params["pageNumber"]), {"data": []}))


def test_listing_params_match_observed_request(settings):
    client, _ = make_client(settings, {})
    params = client.listing_params(2)
    assert params == {"PageSize": 6, "PublishDateId": 5, "pageNumber": 2, "_": 1700000000000}  # observed request


def test_search_param_only_when_configured(settings):
    client, _ = make_client(settings, {})
    assert "search" not in client.listing_params(1, "x")
    settings.data["listing"]["search_param"] = "TenderName"
    assert client.listing_params(1, "منصة")["TenderName"] == "منصة"
    assert client.supports_server_search


def test_iter_listing_stops_on_total_count(settings):
    client, req = make_client(settings, {LIST: _pages()})
    pages = list(client.iter_listing(max_pages=10))
    assert [p.page_number for p in pages] == [1, 2]  # 2 * PageSize(6) >= totalCount(9)
    assert len(req.calls) == 2


def test_iter_listing_stops_on_empty_page(settings):
    settings.data["listing"]["page_size"] = 1
    client, _ = make_client(settings, {LIST: _pages()})
    pages = list(client.iter_listing(max_pages=10))
    assert [p.page_number for p in pages] == [1, 2, 3]
    assert pages[-1].tenders == []


@pytest.mark.parametrize(
    "resp, exc",
    [
        (HttpResponse(401, BASE + LIST, {"content-type": "application/json"}, b"{}"), SessionExpiredError),
        (HttpResponse(403, BASE + LIST, {"content-type": "text/html"}, b""), BlockedError),
        (HttpResponse(429, BASE + LIST, {}, b""), BlockedError),
        (HttpResponse(302, BASE + LIST, {"location": "https://login.etimad.sa/Account/Login?returnUrl=x"}, b""),
         SessionExpiredError),
        (html_response(BASE + LIST, "<html>login</html>"), SessionExpiredError),
        (html_response("https://login.etimad.sa/Account/Login", "{}"), SessionExpiredError),
    ],
)
def test_stop_conditions_raise_without_retry(settings, resp, exc):
    client, req = make_client(settings, {LIST: resp, "https://login.etimad.sa/Account/Login": resp})
    with pytest.raises(exc):
        client.fetch_listing_page(1)
    assert len(req.calls) == 1  # no retry


def test_captcha_marker_in_html_component(settings):
    comp = "/Tender/GetTenderDatesViewComponent"
    client, _ = make_client(settings, {comp: html_response(BASE + comp, '<div class="g-recaptcha"></div>')})
    from etimad_monitor.models import Tender

    with pytest.raises(BlockedError):
        client.fetch_component("dates", Tender(tender_id="1", tender_id_string="s1"))


def test_retry_on_5xx_then_success(settings):
    calls = {"n": 0}

    def route(params):
        calls["n"] += 1
        if calls["n"] == 1:
            return HttpResponse(503, BASE + LIST, {}, b"")
        return json_response(BASE + LIST, {"data": []})

    client, _ = make_client(settings, {LIST: route})
    page = client.fetch_listing_page(1)
    assert page.tenders == [] and calls["n"] == 2


def test_retry_exhausted_on_network_error(settings):
    def route(params):
        raise NetworkError("timeout")

    client, req = make_client(settings, {LIST: route})
    with pytest.raises(NetworkError):
        client.fetch_listing_page(1)
    assert len(req.calls) == 3  # 1 + retry_max_attempts(2)


def test_component_params_are_templated(settings):
    from etimad_monitor.models import Tender

    client, _ = make_client(settings, {})
    url, params = client.component_request("attachments", Tender(tender_id="9", tender_id_string="enc9"))
    assert url == BASE + "/Tender/GetAttachmentsViewComponent"
    assert params == {"tenderIdStr": "enc9"}


def test_bad_json_is_unexpected(settings):
    client, _ = make_client(settings, {LIST: HttpResponse(200, BASE + LIST, {"content-type": "application/json"}, b"{oops")})
    with pytest.raises(UnexpectedResponseError):
        client.fetch_listing_page(1)
