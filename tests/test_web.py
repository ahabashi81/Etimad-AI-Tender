"""Web API tests with a fake Etimad transport (no browser, no network)."""

import json
import time

import pytest
from conftest import make_client
from fastapi.testclient import TestClient
from test_pipeline import _routes

from etimad_monitor.config import DEFAULT_SETTINGS_PATH, deep_merge, load_json
from etimad_monitor.database import Database
from etimad_monitor.keyword_filter import KeywordFilter
from etimad_monitor.config import load_keywords
from etimad_monitor.pipeline import Pipeline
from etimad_monitor.web.app import create_app


@pytest.fixture
def web(tmp_path):
    cfg = deep_merge(load_json(DEFAULT_SETTINGS_PATH), {
        "paths": {"db_path": "data/etimad.db", "raw_dir": "data/raw", "downloads_dir": "downloads",
                  "exports_dir": "exports", "logs_dir": "logs", "storage_state": ".session/state.json"},
        "auth_mode": "session", "listing": {"search_param": None, "page_size": 6},
        "limits": {"request_delay_min_seconds": 0, "request_delay_max_seconds": 0, "retry_backoff_seconds": [0]},
    })
    (tmp_path / "config").mkdir()
    cfg_path = tmp_path / "config" / "settings.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

    def runner(settings, opts):
        client, _ = make_client(settings, _routes())
        db = Database(settings.path("db_path"))
        try:
            return Pipeline(client, db, settings, KeywordFilter.from_config(load_keywords())).run(opts)
        finally:
            db.close()

    app = create_app(str(cfg_path), runner=runner, discoverer=lambda s, t, p: tmp_path / "data" / "raw" / "x")
    return TestClient(app), tmp_path


def _wait(client):
    for _ in range(100):
        job = client.get("/api/jobs/current").json()
        if job and job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_index_and_status_without_session(web):
    client, _ = web
    assert "مراقبة منافسات اعتماد" in client.get("/").text
    status = client.get("/api/status").json()
    assert status["session"]["exists"] is False
    assert "details" in status["unverified"] and "listing" not in status["unverified"]
    r = client.post("/api/jobs", json={"kind": "run", "tender_name": "x"})
    assert r.status_code == 400


def test_single_tender_run_via_api(web):
    client, root = web
    (root / ".session").mkdir()
    (root / ".session" / "state.json").write_text("{}", encoding="utf-8")

    r = client.post("/api/jobs", json={"kind": "run", "tender_name": "منصة الذكاء الاصطناعي"})
    assert r.status_code == 200, r.text
    job = _wait(client)
    assert job["status"] == "done", job
    assert job["result"]["status"] == "ok"
    assert [s["tender_id"] for s in job["result"]["selected"]] == ["1001"]

    rows = client.get("/api/tenders", params={"q": "منصة الذكاء"}).json()
    assert [r["tender_id"] for r in rows] == ["1001"]
    detail = client.get("/api/tenders/1001").json()
    assert detail["selected_by"] == "tender_name"
    assert {d["component"] for d in detail["details"]} >= {"dates", "attachments"}
    downloaded = [a for a in detail["attachments"] if a["status"] == "downloaded"]
    assert downloaded
    f = client.get(f"/api/attachments/{downloaded[0]['id']}/file")
    assert f.status_code == 200 and f.content

    logs = client.get("/api/logs").json()
    assert any(l["tender_id"] == "1001" for l in logs)
    assert client.get("/api/runs").json()[0]["mode"] == "single"

    x = client.post("/api/export", json={"tender_name": "منصة الذكاء الاصطناعي"})
    assert x.status_code == 200 and x.content[:2] == b"PK"  # xlsx (zip)

    assert client.get("/api/status").json()["counts"]["selected"] == 1


def test_keyword_check_and_missing_tender(web):
    client, _ = web
    r = client.post("/api/keywords/check", json={"text": "منصة للذكاء الاصطناعي"}).json()
    assert r["matched"] and r["hits"][0]["term"] == "ذكاء اصطناعي"
    assert client.get("/api/tenders/nope").status_code == 404
    assert client.get("/api/attachments/999/file").status_code == 404


def test_sync_then_browse_with_filters(web):
    client, root = web
    (root / ".session").mkdir()
    (root / ".session" / "state.json").write_text("{}", encoding="utf-8")
    r = client.post("/api/jobs", json={"kind": "sync", "sync_pages": 3})
    assert r.status_code == 200, r.text
    job = _wait(client)
    assert job["status"] == "done" and job["result"]["mode"] == "sync", job
    assert job["result"]["seen"] == 6

    all_rows = client.get("/api/browse", params={"open_only": False}).json()
    assert all_rows["total"] == 6 and all_rows["last_sync"]["status"] == "ok"
    assert all_rows["items"][0]["etimad_url"].startswith("https://tenders.etimad.sa/Tender/DetailsForVisitor?STenderId=")

    matched = client.get("/api/browse", params={"open_only": False, "matched_only": True}).json()
    assert {i["tender_id"] for i in matched["items"]} == {"1001", "1003", "1004", "1006"}

    by_text = client.get("/api/browse", params={"open_only": False, "q": "روبوت"}).json()
    assert [i["tender_id"] for i in by_text["items"]] == ["1004"]

    by_agency = client.get("/api/browse", params={"open_only": False, "agency": "Test Authority"}).json()
    assert [i["tender_id"] for i in by_agency["items"]] == ["1003"]

    facets = client.get("/api/facets").json()
    assert any(f["value"] == "وزارة الاختبار" for f in facets["agency"])
    # fixtures have no deadline -> excluded when only open tenders are requested
    assert client.get("/api/browse").json()["total"] == 0
