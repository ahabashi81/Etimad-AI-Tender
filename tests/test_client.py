import pytest
from conftest import html_response, json_response, make_client

from etimad_monitor.http import (
    BlockedError,
    HttpResponse,
    NetworkError,
    SessionExpiredError,
    UnexpectedResponseError,
)

LIST = "/Tender/AllSupplierTendersForVisitorAsync"
BASE = "https://tenders.etimad.sa"


def _fetch(client):
    """The live search request path: GET the visitor listing and parse it."""
    return client.parse_listing_response(client.get(client.url(LIST), {}, expect="json"), 1)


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
        _fetch(client)
    assert len(req.calls) == 1  # no retry


def test_captcha_marker_in_html_component(settings):
    comp = "/Tender/DetailsForVisitor"
    client, _ = make_client(settings, {comp: html_response(BASE + comp, '<div class="g-recaptcha"></div>')})
    from etimad_monitor.models import Tender

    with pytest.raises(BlockedError):
        client.fetch_component("visitor_page", Tender(tender_id="1", tender_id_string="s1"))


def test_retry_on_5xx_then_success(settings):
    calls = {"n": 0}

    def route(params):
        calls["n"] += 1
        if calls["n"] == 1:
            return HttpResponse(503, BASE + LIST, {}, b"")
        return json_response(BASE + LIST, {"data": []})

    client, _ = make_client(settings, {LIST: route})
    page = _fetch(client)
    assert page.tenders == [] and calls["n"] == 2


def test_retry_exhausted_on_network_error(settings):
    def route(params):
        raise NetworkError("timeout")

    client, req = make_client(settings, {LIST: route})
    with pytest.raises(NetworkError):
        _fetch(client)
    assert len(req.calls) == 3  # 1 + retry_max_attempts(2)


def test_component_params_are_templated(settings):
    from etimad_monitor.models import Tender

    client, _ = make_client(settings, {})
    url, params = client.component_request("visitor_page", Tender(tender_id="9", tender_id_string="enc 9=="))
    assert url == BASE + "/Tender/DetailsForVisitor"
    assert params == {"STenderId": "enc 9=="}


def test_bad_json_is_unexpected(settings):
    client, _ = make_client(settings, {LIST: HttpResponse(200, BASE + LIST, {"content-type": "application/json"}, b"{oops")})
    with pytest.raises(UnexpectedResponseError):
        _fetch(client)
