"""Gate 5.4: the health route, the per-request log and the status page figures."""
import copy
import json
import logging
import os
import sqlite3
import threading
import time

import pytest
from django.conf import settings

from lapse_accounts import requestlog, status


def _reset(monkeypatch):
    """A worker's first request: no answer held and no 30-day figures kept."""
    monkeypatch.setattr(status, "_cache", {"at": 0.0, "data": None})
    monkeypatch.setattr(status, "_figures_30d", {"at": 0.0, "path": None, "data": None})


def test_health_no_key(client):
    r = client.get("/api/v1/meta/health/")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["db"] == "ok"
    assert body["data_version"] and body["version"]
    assert "patentref_version" in body and "text_data_version" in body  # the pin-drift guard reads both commits here
    assert r["Cache-Control"] == "no-store"
    assert r["X-Data-Version"] == body["data_version"]


def test_health_answers_head_without_a_body(client, monkeypatch):
    """UptimeRobot's HTTP check sends HEAD first; until 2026-10-15 the route answered 405 and every check fell back to GET."""
    r = client.head("/api/v1/meta/health/")
    assert r.status_code == 200 and r.content == b""
    assert r["Cache-Control"] == "no-store" and r["X-Data-Version"]
    monkeypatch.setitem(settings.LAPSE_SQLITE, "path", "/nonexistent/none.db")
    assert client.head("/api/v1/meta/health/").status_code == 503
    assert client.post("/api/v1/meta/health/").status_code == 405


def _ur_mirror(tmp_path, read_ago_s, state="up", fetch_ok=True, interval_s=300):
    t = time.time()
    doc = {"source": "UptimeRobot", "fetched_at": status.iso(t - read_ago_s), "fetch_ok": fetch_ok, "error": None if fetch_ok else "HTTP 401",
           "last_ok_at": status.iso(t - read_ago_s),
           "monitor": {"url": "https://patentref.io/api/v1/meta/health/", "state": state, "status_raw": state.upper(), "interval_s": interval_s,
                       "state_since": status.iso(t - 3600), "last_check_at": status.iso(t - read_ago_s - 120), "last_check_ms": 108,
                       "checks_24h": 288, "regions": ["eu"],
                       "last_incident": {"started_at": "2026-10-15T02:52:31.361Z", "duration_s": 276, "reason": "404 Not Found", "status": "Resolved"}}}
    d = tmp_path / "status_mirror"
    d.mkdir(exist_ok=True)
    (d / "uptimerobot.json").write_text(json.dumps(doc))
    return str(d / "uptimerobot.json")


def test_external_check_figures(tmp_path):
    x = status.external_check_figures(str(tmp_path / "missing.json"))
    assert x["configured"] is False and x["state"] is None and x["note"] == "not set up yet"
    x = status.external_check_figures(_ur_mirror(tmp_path, 60))
    assert x["configured"] and x["fresh"] and x["state"] == "up" and x["interval_minutes"] == 5 and x["last_check_age_minutes"] == 3
    assert x["last_incident"] == {"started_at": "2026-10-15T02:52:31Z", "duration_s": 276, "reason": "404 Not Found", "status": "resolved"}
    assert x["regions"] == ["eu"] and x["checks_24h"] == 288 and x["note"] == ""
    x = status.external_check_figures(_ur_mirror(tmp_path, 20 * 60, fetch_ok=False))
    assert x["fresh"] is False and x["note"] == "the last read of the UptimeRobot record failed"


def test_status_page_shows_the_external_check(client, monkeypatch, tmp_path):
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl")})
    (tmp_path / "reports").mkdir()
    html = client.get("/api/v1/meta/status/").content.decode()
    assert "External check" in html and "its record is not set up yet" in html
    _ur_mirror(tmp_path, 60)
    _reset(monkeypatch)
    html = client.get("/api/v1/meta/status/").content.decode()
    assert "UptimeRobot checks <code>/api/v1/meta/health/</code> from its own network (region EU) every 5 minutes" in html
    assert '<span class="pill ok">up</span>' in html and "answered in 108 ms" in html and "stale" not in html
    # release W: checks_24h is the number of points of UptimeRobot's response-time series (about 323 a day at 60 s
    # checks, while UptimeRobot ran about 1,300 checks), so the page says what it counts; the JSON key stays for the API
    assert "<dt>Response-time points, last 24 h</dt><dd>288 (points of UptimeRobot" in html and "not a count of checks" in html
    assert "Checks, last 24 h" not in html
    d = client.get("/api/v1/meta/status.json").json()
    assert d["external_check"]["state"] == "up" and d["external_check"]["fresh"] is True and d["state"][0] == "ok"
    text = client.get("/api/v1/meta/status.json").content.decode()
    for banned in (str(tmp_path), "apiKey", "status_mirror"):
        assert banned not in text, banned
    low = html.lower()
    for banned in ("gate 5", "desk", "checklist", "ops/"):
        assert banned not in low, banned
    _ur_mirror(tmp_path, 60, state="down")
    _reset(monkeypatch)
    d = client.get("/api/v1/meta/status.json").json()
    assert d["state"] == ["degraded", "UptimeRobot reports the API down from its network; the box itself answers."]
    _ur_mirror(tmp_path, 30 * 60, state="down")  # an old reading never changes the state line
    _reset(monkeypatch)
    d = client.get("/api/v1/meta/status.json").json()
    assert d["state"][0] == "ok" and d["external_check"]["fresh"] is False
    assert "stale" in client.get("/api/v1/meta/status/").content.decode()


def test_status_page_says_every_minute_at_60_s_checks(client, monkeypatch, tmp_path):
    # release W: UptimeRobot Solo checks every 60 s since 2026-10-28; the page said "every 1 minutes"
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl")})
    (tmp_path / "reports").mkdir()
    _ur_mirror(tmp_path, 60, interval_s=60)
    html = client.get("/api/v1/meta/status/").content.decode()
    assert "from its own network (region EU) every minute and confirms" in html and "every 1 minutes" not in html
    assert client.get("/api/v1/meta/status.json").json()["external_check"]["interval_minutes"] == 1


def test_health_503_when_db_missing(client, monkeypatch):
    monkeypatch.setitem(settings.LAPSE_SQLITE, "path", "/nonexistent/none.db")
    r = client.get("/api/v1/meta/health/")
    assert r.status_code == 503
    assert r.json()["ok"] is False


def test_request_log_rows(tmp_path, monkeypatch):
    path = str(tmp_path / "usage.sqlite3")
    monkeypatch.setattr(settings, "USAGE_LOG_SQLITE_PATH", path)
    monkeypatch.setattr(settings, "USAGE_LOG_BACKEND", "sqlite")
    w = requestlog._Writer()
    t = time.time()
    w.add((t, 200, 12.5, "abcdefgh", "/api/v1/patent/", "GET"))
    w.add((t, 403, 0.4, "", "/api/v1/patent/", "GET"))
    w.add((t, 500, 20000.0, "abcdefgh", "/api/v1/patent/", "POST"))
    w.add((t, 200, 3.0, "", "/api/v1/meta/health/", "GET"))
    w.add((t, 404, 1.0, "", "/wp-admin/install.php", "GET"))
    w.flush()
    con = sqlite3.connect(path)
    assert con.execute("SELECT COUNT(*) FROM request_log").fetchone()[0] == 5
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    con.close()
    f = status.request_figures(path, t - 60)
    assert f["requests"] == 3 and f["meta_requests"] == 1 and f["other_requests"] == 1
    assert f["ok"] == 1 and f["rejected"] == 1 and f["server_errors"] == 1 and f["client_errors"] == 0
    assert f["admitted"] == 2 and f["p50_ms"] == 12.5 and f["p95_ms"] == 20000.0
    assert f["server_error_rate"] == pytest.approx(33.333, abs=0.01)


def _log_rows(path, rows):
    con = requestlog.connect(path)
    con.executemany("INSERT INTO request_log VALUES (?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def test_request_figures_count_documented_501s_and_own_requests_apart(tmp_path):
    """Independent audit 7, B22: the 24-hour 5xx figure read 7 percent on the box, all of it the documented 501s of the
    deferred endpoints and the contract run's deliberate 500s. Those are not server errors of the service."""
    path = str(tmp_path / "usage_b22.sqlite3")
    t = time.time()
    _log_rows(path, [
        (t, 200, 10.0, "userkey1", "/api/v1/patent/", "GET"),
        (t, 501, 2.0, "userkey1", "/api/v1/publication/", "GET"),           # documented: not served
        (t, 501, 2.0, "userkey1", "/api/v1/publication/rel_app_text/", "GET"),
        (t, 501, 2.0, "userkey1", "/api/v1/wipo", "GET"),
        (t, 501, 2.0, "userkey1", "/api/v1/nber_subcategory/12/", "GET"),
        (t, 500, 30.0, "userkey1", "/api/v1/patent/", "GET"),               # a server error another client got
        (t, 501, 3.0, "userkey1", "/api/v1/patent/", "GET"),                # a 501 on a served route is one too
        (t, 403, 0.2, "", "/api/v1/patent/", "GET"),
        (t, 500, 4.0, "ownkey01", "/api/v1/patent/", "GET"),                # the contract run's deliberate 500
        (t, 501, 1.0, "ownkey01", "/api/v1/cpc_class/", "GET"),
        (t, 200, 900.0, "ownkey01", "/api/v1/patent/", "GET"),              # the service's own latency is not shown either
        (t, 200, 1.0, "ownkey01", "/api/v1/meta/usage/", "GET"),            # meta and other paths are counted as before
        (t - 7200, 500, 1.0, "userkey1", "/api/v1/patent/", "GET"),         # outside the window
    ])
    f = status.request_figures(path, t - 60, own={"ownkey01"})
    assert f["requests"] == 8 and f["own_requests"] == 3 and f["meta_requests"] == 1
    assert f["ok"] == 1 and f["rejected"] == 1 and f["client_errors"] == 0
    assert f["not_served"] == 4 and f["server_errors"] == 2
    assert f["server_error_rate"] == pytest.approx(25.0) and f["error_rate"] == pytest.approx(25.0)
    assert f["max_ms"] == 30.0  # the own 900 ms request is not in the latency figures
    f = status.request_figures(path, t - 60, own=set())  # without the operator key everything counts, the 501s still apart
    assert f["requests"] == 11 and f["own_requests"] == 0 and f["not_served"] == 5 and f["server_errors"] == 3


from lapse_accounts.keyless_lane import KEYLESS_PREFIX  # noqa: E402  (release AO)

KL = {KEYLESS_PREFIX}   # release AO: own_key_prefixes() names the keyless lane's prefix beside the keys


def test_own_key_prefixes_from_the_operator_key_file(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
    k = tmp_path / "test_api_key.txt"
    k.write_text("abcd1234.notarealsecretvalue\n")
    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_FILES", None, raising=False)
    monkeypatch.setenv("LAPSE_API_KEY_FILE", str(k))
    assert status.own_key_prefixes() - KL == {"abcd1234"}
    k.write_text("rotated9.another\n")  # read again only after OWN_KEY_SECONDS
    assert status.own_key_prefixes() - KL == {"abcd1234"}
    monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
    assert status.own_key_prefixes() - KL == {"rotated9"}
    for files, want in (([str(tmp_path / "missing.txt")], set()), ([str(k)], {"rotated9"})):
        monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
        monkeypatch.setattr(settings, "LAPSE_OWN_KEY_FILES", files, raising=False)
        assert status.own_key_prefixes() - KL == want
    k.write_text("nodotinthisline\n")  # never compare a whole key
    monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
    assert status.own_key_prefixes() - KL == set()


def test_own_key_prefixes_add_the_probe_key_file_and_the_beta_env_file(tmp_path, monkeypatch, capsys, caplog):
    """Release Y: the probe's key file (first line) and the beta test account's env file (its BETA_TEST_API_KEY line)
    join the operator key; each is read in the process and nothing of it is printed or logged."""
    def fake(p):  # made-up keys, built here so no key-like literal sits in the file
        return ".".join((p, "z" * 24))

    op, probe, beta = tmp_path / "test_api_key.txt", tmp_path / "probe_key.txt", tmp_path / "beta_test_account.env"
    op.write_text(fake("oper0001") + "\n")
    probe.write_text(fake("probe002") + "\n")
    beta.write_text("BETA_TEST_EMAIL=someone@example.com\nBETA_TEST_PASSWORD=" + "p" * 12 + "\nBETA_TEST_API_KEY=" + fake("beta0003") + "\n")
    extra = [str(probe), (str(beta), "BETA_TEST_API_KEY")]

    def prefixes():
        monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
        got = status.own_key_prefixes()
        assert KEYLESS_PREFIX in got   # release AO: the keyless lane's prefix, always among the own
        return got - KL

    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_FILES", None, raising=False)
    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_EXTRA_FILES", extra, raising=False)
    monkeypatch.setenv("LAPSE_API_KEY_FILE", str(op))
    with caplog.at_level("DEBUG"):
        assert prefixes() == {"oper0001", "probe002", "beta0003"}
    for form in ('export BETA_TEST_API_KEY="{}"\n', "BETA_TEST_API_KEY='{}'\n", "  BETA_TEST_API_KEY = {}\n"):
        beta.write_text("BETA_TEST_EMAIL=someone@example.com\n" + form.format(fake("beta0004")))
        got = prefixes()
        if form.startswith("  BETA_TEST_API_KEY ="):  # "NAME = value" is not the NAME= form: not read
            assert got == {"oper0001", "probe002"}
        else:
            assert got == {"oper0001", "probe002", "beta0004"}
    beta.write_text("BETA_TEST_EMAIL=someone@example.com\n")  # no key line: the others still count
    assert prefixes() == {"oper0001", "probe002"}
    beta.write_bytes(b"\xff\xfe\x00 not text")  # unreadable as text: no prefix, no error
    assert prefixes() == {"oper0001", "probe002"}
    beta.unlink()
    probe.unlink()
    assert prefixes() == {"oper0001"}
    for bad in ((str(beta),), (str(beta), ""), ("", "BETA_TEST_API_KEY"), "", None):
        monkeypatch.setattr(settings, "LAPSE_OWN_KEY_EXTRA_FILES", [bad], raising=False)
        assert prefixes() == {"oper0001"}
    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_FILES", [str(op)], raising=False)  # set, it replaces the whole list
    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_EXTRA_FILES", extra, raising=False)
    assert prefixes() == {"oper0001"}
    out = capsys.readouterr()
    shown = out.out + out.err + caplog.text
    for p in ("oper0001", "probe002", "beta0003", "beta0004", "z" * 24, "p" * 12):
        assert p not in shown


def test_the_settings_name_the_probe_and_beta_files_in_the_data_folder():
    """On the box the data folder is /data/api (LAPSE_DATA_DIR); in tests it is the scratch folder, so the suites never
    read the box's own key files."""
    from pathlib import Path

    extra = settings.LAPSE_OWN_KEY_EXTRA_FILES
    assert [Path(extra[0]).name, Path(extra[1][0]).name, extra[1][1]] == ["probe_key.txt", "beta_test_account.env", "BETA_TEST_API_KEY"]
    assert Path(extra[0]).parent == Path(extra[1][0]).parent == Path(os.environ["LAPSE_DATA_DIR"])
    assert not Path(extra[0]).exists() and not Path(extra[1][0]).exists()


def test_deferred_routes_are_the_routes_of_the_deferred_data_sets():
    """DEFERRED_ROUTES names exactly the first path segments of API/urls.py whose view reads an index of
    DEFERRED_INDICES, and no route of a served data set shares one."""
    import re

    from API import urls
    from API.lapse_errors import DEFERRED_INDICES, DEFERRED_ROUTES, is_deferred_route

    deferred, served = set(), set()
    for p in urls.urlpatterns:
        cls = getattr(p.callback, "view_class", None) or getattr(p.callback, "cls", None)
        try:
            index = getattr(cls(), "index", None)
        except Exception:  # noqa: BLE001 - a view that needs arguments to build reads no index
            index = None
        seg = re.split(r"[/?<$]", str(p.pattern).lstrip("^"))[0]
        if index is None:
            continue
        (deferred if index in DEFERRED_INDICES else served).add(seg)
    assert deferred == set(DEFERRED_ROUTES)
    assert not deferred & served
    assert is_deferred_route("/api/v1/publication/rel_app_text/") and is_deferred_route("/api/v1/wipo")
    assert not is_deferred_route("/api/v1/patent/rel_app_text/") and not is_deferred_route("/api/v1/g_claim/")
    assert not is_deferred_route("/api/v1/meta/") and not is_deferred_route("/registry/publication/")


def test_status_page_shows_not_served_and_own_checks(client, monkeypatch, tmp_path):
    path = str(tmp_path / "usage_page.sqlite3")
    t = time.time()
    _log_rows(path, [(t, 501, 2.0, "userkey1", "/api/v1/publication/", "GET"), (t, 500, 4.0, "ownkey01", "/api/v1/patent/", "GET")])
    monkeypatch.setattr(settings, "USAGE_LOG_SQLITE_PATH", path)
    _reset(monkeypatch)
    monkeypatch.setattr(status, "_own_cache", {"at": time.time(), "prefixes": frozenset({"ownkey01"})})
    d = client.get("/api/v1/meta/status.json").json()["requests_24h"]
    assert d["requests"] == 1 and d["not_served"] == 1 and d["server_errors"] == 0 and d["own_requests"] == 1
    assert d["server_error_rate"] == 0.0
    html = client.get("/api/v1/meta/status/").content.decode()
    assert "Not served (documented 501)" in html and "own checks (not in the figures above)" in html
    text = client.get("/api/v1/meta/status.json").content.decode()
    assert "ownkey01" not in text and "ownkey01" not in html  # no key prefix reaches a reader
    low = html.lower()
    for banned in ("contract", "deploy", "audit", "gate ", "bundle", "test_api_key", "operator key"):
        assert banned not in low, banned


def test_request_log_middleware_records(client, monkeypatch, tmp_path):
    path = str(tmp_path / "usage2.sqlite3")
    monkeypatch.setattr(settings, "USAGE_LOG_SQLITE_PATH", path)
    monkeypatch.setattr(settings, "USAGE_LOG_BACKEND", "sqlite")
    monkeypatch.setattr(requestlog, "writer", requestlog._Writer())
    # the middleware instance read its switch at construction; drive it directly
    from django.http import HttpResponse
    from django.test import RequestFactory

    mw = requestlog.RequestLogMiddleware(lambda req: HttpResponse("x"))
    mw.on = True

    req = RequestFactory().get("/api/v1/meta/health/", HTTP_X_API_KEY="prefix12.secretpart")
    mw(req)
    requestlog.writer.flush()
    con = sqlite3.connect(path)
    row = con.execute("SELECT status, prefix, path, method FROM request_log").fetchone()
    assert row == (200, "prefix12", "/api/v1/meta/health/", "GET")


def _hist(tmp_path, probes):
    p = tmp_path / "history.json"
    p.write_text(json.dumps({"probes": probes}))
    return str(p)


def test_uptime_rule(tmp_path):
    base = "2026-10-06T04:%02d:00Z"
    probes = [{"t": base % m, "ok": ok, "status": 200 if ok else 0, "ms": 100}
              for m, ok in ((0, True), (5, True), (10, False), (15, True), (20, False), (25, False), (30, False), (35, True), (40, True))]
    now = status.parse_iso("2026-10-06T04:45:00Z")
    u = status.uptime_figures(_hist(tmp_path, probes), now)
    # 04:10 alone: nothing. 04:20 -> 04:25 -> 04:30: two spans of 5 minutes.
    assert u["down_minutes"] == 10.0
    assert u["failed_probes"] == 4 and u["probes"] == 9
    assert u["elapsed_minutes"] == 58
    assert u["uptime_percent"] == pytest.approx(100 * (1 - 10 / 58), abs=0.001)
    assert len(u["outages"]) == 1 and u["outages"][0]["from"] == "2026-10-06T04:20:00Z" and u["outages"][0]["to"] == "2026-10-06T04:30:00Z"
    assert u["last_probe"]["ok"] is True


def test_uptime_gap_cap_and_open_outage(tmp_path):
    probes = [{"t": "2026-10-06T05:00:00Z", "ok": False}, {"t": "2026-10-06T07:00:00Z", "ok": False}]
    u = status.uptime_figures(_hist(tmp_path, probes), status.parse_iso("2026-10-06T07:01:00Z"))
    assert u["down_minutes"] == status.MAX_DOWN_SPAN_MIN  # a two-hour gap between runs is missing runs, not two hours down
    assert u["outages"][-1].get("open") is True


def test_uptime_no_history(tmp_path):
    u = status.uptime_figures(str(tmp_path / "missing.json"))
    assert u["uptime_percent"] is None and "no probe history" in u["note"]


def test_official_uptime_github_before_the_switch_uptimerobot_after(tmp_path):
    # GitHub: a 10-minute outage before the switch, and a 5-minute one after it (which no longer counts)
    probes = [{"t": t, "ok": ok} for t, ok in (("2026-10-10T00:00:00Z", True), ("2026-10-10T00:05:00Z", False), ("2026-10-10T00:10:00Z", False),
                                               ("2026-10-10T00:15:00Z", False), ("2026-10-10T00:20:00Z", True),
                                               ("2026-10-16T00:00:00Z", False), ("2026-10-16T00:05:00Z", False), ("2026-10-16T00:10:00Z", True))]
    now = status.parse_iso("2026-10-17T00:00:00Z")
    up = status.uptime_figures(_hist(tmp_path, probes), now)
    assert up["down_minutes"] == 15.0 and up["down_minutes_before_switch"] == 10.0
    # no UptimeRobot reading on the box: the GitHub rule counts after the switch too
    o = status.official_uptime(up, status.external_check_figures(str(tmp_path / "missing.json"), now), now)
    assert o["down_minutes"] == 15.0 and o["observer_after"] == "GitHub probe" and "not on the box yet" in o["note"]
    # with the mirror: the setup incident before the switch is not counted; a resolved 6-minute incident after it is,
    # and an open one counts up to now while the reading is fresh
    path = tmp_path / "status_mirror" / "uptimerobot.json"
    path.parent.mkdir(exist_ok=True)
    doc = {"fetch_ok": True, "last_ok_at": "2026-10-16T23:59:00Z", "monitor": {"state": "down", "interval_s": 300},
           "incidents": [{"started_at": "2026-10-15T02:52:31.361Z", "duration_s": 276, "status": "Resolved", "reason": "404 Not Found"},
                         {"started_at": "2026-10-16T12:00:00Z", "duration_s": 360, "status": "Resolved", "reason": "503 Service Unavailable"},
                         {"started_at": "2026-10-16T23:50:00Z", "duration_s": 300, "status": "Ongoing", "reason": "Connection Timeout"}]}
    path.write_text(json.dumps(doc))
    ext = status.external_check_figures(str(path), now)
    o = status.official_uptime(up, ext, now)
    assert o["observer_after"] == "UptimeRobot" and o["down_minutes_before_switch"] == 10.0
    assert o["down_minutes_after_switch"] == 16.0  # 6 + 10 (the open one, 23:50 to now)
    assert o["down_minutes"] == 26.0 and [r["minutes"] for r in o["incidents_after_switch"]] == [6.0, 10.0]
    elapsed = int((now - status.parse_iso(status.UPTIME_CLOCK_START)) / 60)
    assert o["elapsed_minutes"] == elapsed and o["uptime_percent"] == pytest.approx(100 * (1 - 26 / elapsed), abs=0.0001)
    # a stale reading: the open incident counts only up to the last read, and the note says so
    later = now + 3600
    o = status.official_uptime(status.uptime_figures(_hist(tmp_path, probes), later), status.external_check_figures(str(path), later), later)
    assert o["down_minutes_after_switch"] == 15.0 and "last read 61 minutes ago" in o["note"]


def test_status_page_tile_uses_the_official_figure(client, monkeypatch, tmp_path):
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl")})
    (tmp_path / "reports").mkdir()
    _ur_mirror(tmp_path, 60)
    d = client.get("/api/v1/meta/status.json").json()
    assert d["uptime_official"]["observer_after"] == "UptimeRobot" and d["uptime_official"]["switch_at"] == "2026-10-15T02:57:08Z"
    html = client.get("/api/v1/meta/status/").content.decode()
    assert "the GitHub probe until 2026-10-15 02:57 UTC" in html and "then UptimeRobot" in html
    assert "its incidents are the down time of the uptime figure" in html


def test_status_page_and_json(client, monkeypatch, tmp_path):
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl")})
    (tmp_path / "reports").mkdir()
    (tmp_path / "reports" / "alerts.jsonl").write_text(json.dumps({"time": status.iso(time.time()), "check": "disk_data", "state": "breach", "detail": "12 GB free"}) + "\n")
    (tmp_path / "bj.jsonl").write_text('{"time":"2026-10-07T00:18:26Z","ok":true,"drive":"ok","storage_box":"skipped","seconds":95}\n')
    r = client.get("/api/v1/meta/status/")
    assert r.status_code == 200 and r["Content-Type"].startswith("text/html")
    assert r["Cache-Control"] == "public, max-age=60"
    html = r.content.decode()
    # release AD: an open alert of the box, with the API answering, reads "API up, 1 alert open on the box" and names the alert
    assert "Status | PatentRef" in html and "API up, 1 alert open on the box" in html and "disk_data" in html and "prefers-color-scheme: dark" in html
    assert "free space on the data disk (disk_data, since " in html
    assert "n/a" in html  # no probe history: the uptime tile says so instead of a number
    assert "—" not in html
    j = client.get("/api/v1/meta/status.json")
    assert j.status_code == 200
    d = j.json()
    assert d["state"][0] == "degraded" and d["box"]["backup"]["ok"] is True and d["alerts"]["open"][0]["check"] == "disk_data"
    assert d["uptime"]["clock_start"] == "2026-10-06T03:47:00Z"
    j2 = client.get("/api/v1/meta/status/?format=json")
    assert j2.json()["generated_at"] == d["generated_at"]  # the 60 s cache served the same figures


def test_public_status_shows_no_paths_desk_ids_or_sizes(client, monkeypatch, tmp_path):
    """2.11 re-audit 2026-10-08: status.json is keyless and carried a server path, desk ids, disk and memory sizes.
    Both public forms now go through public_view()."""
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl"), "disks": ["/"]})
    (tmp_path / "reports").mkdir()
    (tmp_path / "status_mirror").mkdir()
    (tmp_path / "status_mirror" / "history.json").write_text(json.dumps({"probes": [{"t": status.iso(time.time() - 60), "ok": True, "status": 200}]}))
    (tmp_path / "reports" / "alerts.jsonl").write_text(json.dumps({"time": status.iso(time.time()), "check": "disk_data", "state": "breach",
                                                                   "detail": "/data: 12.0 GB free (1.0%)", "host": "patentref-us1", "desk_id": "0d1609c2c8"}) + "\n")
    (tmp_path / "reports" / "watchdog_state.json").write_text(json.dumps({"last_run": status.iso(time.time()), "checks": {
        "disk_root": {"ok": True, "fails": 0, "detail": "/: 106.1 GB free (84.0%)", "checked": "2026-10-08T23:37:13Z", "desk_id": None},
        "disk_data": {"ok": False, "fails": 3, "detail": "/data: 12.0 GB free (1.0%), threshold 250 GB", "checked": "2026-10-08T23:37:13Z",
                      "breach_since": "2026-10-08T23:30:00Z", "desk_id": "0d1609c2c8"},
        "memory": {"ok": True, "fails": 0, "detail": "MemAvailable 55.1 GB, threshold 4 GB", "desk_id": "9c141fcaa7"}}}))
    (tmp_path / "bj.jsonl").write_text('{"time":"2026-10-07T00:18:26Z","ok":true,"drive":"ok","storage_box":"skipped","seconds":95}\n')

    full = status.collect()
    assert full["uptime"]["source"].startswith(str(tmp_path))  # the internal figures still know where they came from
    assert full["box"]["disks"][0]["total_gb"] > 0

    r = client.get("/api/v1/meta/status.json")
    assert r.status_code == 200
    text = r.content.decode()
    d = r.json()
    for banned in (str(tmp_path), "/data", "0d1609c2c8", "9c141fcaa7", "desk_id", "_gb", "GB", "MemAvailable", "patentref-us1",
                   '"load"', '"cpus"', '"detail"', '"mount"'):
        assert banned not in text, banned
    assert d["uptime"]["source"] == status.PUBLIC_PROBE_SOURCE
    assert d["box"]["disks"] == [{"name": "system", "free_percent": d["box"]["disks"][0]["free_percent"], "ok": True}]
    assert isinstance(d["box"]["disks"][0]["free_percent"], float)
    assert d["box"]["memory"]["ok"] is True and "available_percent" in d["box"]["memory"]
    assert d["box"]["watchdog"]["checks"]["disk_data"] == {"ok": False, "fails": 3, "checked": "2026-10-08T23:37:13Z",
                                                          "breach_since": "2026-10-08T23:30:00Z", "last_alert": None}
    assert d["alerts"]["open"][0] == {"time": d["alerts"]["open"][0]["time"], "check": "disk_data", "state": "breach"}
    assert d["state"][0] == "degraded"

    html = client.get("/api/v1/meta/status/").content.decode()
    for banned in (str(tmp_path), "/data", "0d1609c2c8", "GB", "MemAvailable", "CPUs", "Load average"):
        assert banned not in html, banned
    assert "Disk, system" in html and "disk_data" in html
    # 2026-10-11 audits, finding G1: no internal machinery on the public page (it read "(gate 5.8 clock)" and "operator desk")
    low = html.lower()
    for banned in ("gate 5", "desk", "checklist", "scaffold", "ops/"):
        assert banned not in low, banned


def test_status_page_names_the_build_checks_in_plain_words(client, monkeypatch, tmp_path):
    """Independent audit 3 of 2026-10-12, B4: the HTML page gives the build checks plain labels; status.json keeps the keys
    (stable field names)."""
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl")})
    (tmp_path / "reports").mkdir()
    keys = ["fetch", "tripwire", "build", "integrity", "count_deltas", "contract_examples", "backtest_gate", "expiry_audit", "new_check"]
    (tmp_path / "snapshot_current.json").write_text(json.dumps({
        "data_version": "20261006.5", "verdict": "PASS", "built_at": "2026-10-09T01:20:00Z", "swapped": True,
        "swapped_at": "2026-10-09T01:23:38Z", "gates": {k: {"status": "pass"} for k in keys}}))
    html = client.get("/api/v1/meta/status/").content.decode()
    # the labels of the bundle 4 wording review of 2026-10-12 (patentref ops/reviews/2026-10-12_bundle-4_wording_review.md, item 1)
    assert ("Checks of the live build</dt><dd>USPTO files fetched: pass; file formats unchanged: pass; database built: pass; database "
            "integrity: pass; row counts against the previous build: pass; the PatentsView API's example queries: pass; "
            "history-match score tested on past patents: pass; expiry audit of known patents: pass; new check: pass</dd>") in html.replace("&#x27;", "'")
    for code in ("count_deltas", "tripwire", "contract_examples", "backtest_gate", "expiry_audit", "<code>fetch"):
        assert code not in html, code
    d = client.get("/api/v1/meta/status.json").json()
    assert list(d["refresh"]["current"]["gates"]) == keys and d["refresh"]["current"]["gates"]["count_deltas"] == "pass"


# ---------------------------------------------------------------- release AB: the status page under load
# At each minute's end every thread of a worker computed the figures again, about 3.5 s with the 30-day request figures
# (nine scans of the request log, 1.76 million rows on the box), so a status request could wait that long once a minute
# in each worker. The 30-day figures are now kept 10 minutes, and past the minute one thread computes the next answer
# while every request gets the answer the worker holds.

STATUS_KEYS = ["generated_at", "cache_seconds", "service", "uptime", "external_check", "keyed_check", "uptime_official", "requests_24h",
               "requests_30d", "refresh", "box", "alerts", "state"]
FIGURE_KEYS = ["requests", "meta_requests", "other_requests", "ok", "client_errors", "rejected", "server_errors", "not_served",
               "admitted", "p50_ms", "p95_ms", "max_ms", "error_rate", "server_error_rate", "own_requests"]


class _Clock:
    """status.time for a test: time() answers the value set here, so the minute of the answer and the 10 minutes of the
    30-day figures can be stepped through."""

    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t


def _ab_paths(monkeypatch, tmp_path):
    """The status files in tmp_path and a usage log of three rows (one a documented 501); no own key file is read."""
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl"), "disks": ["/"]})
    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_FILES", [], raising=False)
    monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
    (tmp_path / "reports").mkdir(exist_ok=True)
    path = str(tmp_path / "usage_ab.sqlite3")
    t = time.time()
    _log_rows(path, [(t - 3 * 86400, 200, 10.0, "userkey1", "/api/v1/patent/", "GET"),
                     (t - 60, 200, 20.0, "userkey1", "/api/v1/patent/", "GET"),
                     (t - 30, 501, 2.0, "userkey1", "/api/v1/publication/", "GET")])
    monkeypatch.setattr(settings, "USAGE_LOG_SQLITE_PATH", path)
    return path, t


def _slow(answer, calls, started, gate):
    """A collect() that waits for the test's word."""
    def collect():
        calls.append(1)
        started.set()
        assert gate.wait(10)
        return answer() if callable(answer) else answer
    return collect


def test_the_30_day_figures_are_kept_ten_minutes(monkeypatch, tmp_path):
    """The 30-day figures are read at most every FIGURES_30D_SECONDS in a worker, the 24-hour figures on every computation;
    another usage-log file is read at once, and an answer with an error is not kept."""
    _reset(monkeypatch)
    path, t = _ab_paths(monkeypatch, tmp_path)
    scans = []
    real = status.request_figures
    monkeypatch.setattr(status, "request_figures", lambda p, since, **kw: scans.append(since) or real(p, since, **kw))
    assert status.FIGURES_30D_SECONDS == 600 and status.CACHE_SECONDS == 60
    a = status.figures_30d(path, t)
    assert a["requests"] == 3 and a["not_served"] == 1 and scans == [t - 30 * 86400]
    _log_rows(path, [(t, 500, 30.0, "userkey1", "/api/v1/patent/", "GET")])
    assert status.figures_30d(path, t + 599) == a and len(scans) == 1                     # kept: no scan
    b = status.figures_30d(path, t + 600)                                                 # read again after its 600 s
    assert b["requests"] == 4 and b["server_errors"] == 1 and scans[-1] == t + 600 - 30 * 86400
    other = str(tmp_path / "usage_other.sqlite3")
    _log_rows(other, [(t, 200, 1.0, "userkey2", "/api/v1/patent/", "GET")])
    assert status.figures_30d(other, t + 601)["requests"] == 1 and len(scans) == 3        # another file: read at once
    # through collect(): the 24-hour figures move each time, the 30-day ones after their 600 s
    _reset(monkeypatch)
    clock = _Clock(t + 700)
    monkeypatch.setattr(status, "time", clock)
    d1 = status.collect()
    _log_rows(path, [(t + 650, 200, 5.0, "userkey1", "/api/v1/patent/", "GET")])
    clock.t += 300
    d2 = status.collect()
    assert d2["requests_24h"]["requests"] == d1["requests_24h"]["requests"] + 1 and d2["requests_30d"] == d1["requests_30d"]
    clock.t += 300
    assert status.collect()["requests_30d"]["requests"] == d1["requests_30d"]["requests"] + 1
    # an answer with an error is not kept: the next computation reads again
    _reset(monkeypatch)
    monkeypatch.setattr(status, "request_figures", lambda p, since, **kw: scans.append(since) or {"requests": 0, "error": "OperationalError"})
    n = len(scans)
    assert status.figures_30d(path, t)["error"] == "OperationalError" and status.figures_30d(path, t + 1)["error"] == "OperationalError"
    assert len(scans) == n + 2 and status._figures_30d["data"] is None


# ---------------------------------------------------------------- release AC: the status page computes in the request
# Release AB computed the next answer in a thread of its own (status-refresh) and served the answer held meanwhile: a visit
# got the figures stored at the previous visit to that server process, so with few visits most answers showed figures hours
# old. The request that finds the answer old now computes the next one itself, no thread is started, a computation held over
# BUSY_SECONDS is taken over, a failed one leaves the answer held (its error class logged once), and an answer STALE_SECONDS
# old is never served.


class _Warnings(logging.Handler):
    """The records status.log emits during a test."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def lines(self):
        return [r.getMessage() for r in self.records]


@pytest.fixture
def warnings_log(monkeypatch):
    h = _Warnings()
    status.log.addHandler(h)
    monkeypatch.setattr(status.log, "level", logging.DEBUG)
    monkeypatch.setattr(status.log, "disabled", False)
    yield h
    status.log.removeHandler(h)


def _answers():
    """A collect() that gives a new answer on each call (n counts the calls) without reading anything."""
    calls = []

    def collect():
        calls.append(1)
        return {"generated_at": f"answer {len(calls)}", "n": len(calls)}
    return collect, calls


def _held(monkeypatch, clock, age, data=None):
    """A worker that holds an answer `age` seconds old and runs no computation."""
    data = data if data is not None else {"generated_at": "held", "n": 0}
    monkeypatch.setattr(status, "_cache", {"at": clock.t - age, "data": data})
    return data


def test_cached_starts_no_thread(monkeypatch, warnings_log):
    """No path of cached() starts a thread: the first answer, a hit, the minute's end, a failure, a 503 and a stuck flag
    taken over all run in the request's own thread. The module has no Thread( left in it."""
    import inspect

    assert "Thread(" not in inspect.getsource(status) and not hasattr(status, "_refresh")
    started = []
    real_start = threading.Thread.start
    monkeypatch.setattr(threading.Thread, "start", lambda self: started.append(self.name) or real_start(self))
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(status, "time", clock)
    _reset(monkeypatch)
    collect, calls = _answers()
    monkeypatch.setattr(status, "collect", collect)
    before = {th.ident for th in threading.enumerate()}
    assert status.cached()["n"] == 1                       # the first answer
    assert status.cached()["n"] == 1                       # a hit
    clock.t += status.CACHE_SECONDS
    assert status.cached()["n"] == 2                       # the minute's end: computed in this request
    monkeypatch.setattr(status, "collect", lambda: 1 / 0)
    clock.t += status.CACHE_SECONDS
    assert status.cached()["n"] == 2                       # a failure: the answer held
    clock.t += status.STALE_SECONDS
    assert status.cached() is None                         # stale: nothing served
    status._cache["busy"] = (clock.t - status.BUSY_SECONDS, object())
    monkeypatch.setattr(status, "collect", collect)
    assert status.cached()["n"] == 3                       # a stuck flag taken over
    assert started == [] and {th.ident for th in threading.enumerate()} == before
    assert not [th for th in threading.enumerate() if th.name == "status-refresh"]


def test_a_stale_answer_is_recomputed_by_the_next_request(monkeypatch):
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(status, "time", clock)
    _reset(monkeypatch)
    collect, calls = _answers()
    monkeypatch.setattr(status, "collect", collect)
    assert status.cached()["n"] == 1 and len(calls) == 1
    clock.t += status.CACHE_SECONDS - 1
    assert status.cached()["n"] == 1 and len(calls) == 1    # inside its minute: held, nothing computed
    clock.t += 1
    assert status.cached()["n"] == 2 and len(calls) == 2    # at its minute: the request that finds it old computes it
    assert status.cached()["n"] == 2 and len(calls) == 2
    assert status._cache["at"] == clock.t and status._cache.get("busy") is None and status._cache.get("failed") is None
    clock.t += 3 * 3600                                     # a worker that answered nothing for hours
    assert status.cached()["n"] == 3 and len(calls) == 3


def test_other_requests_get_the_answer_held_while_one_computes(monkeypatch):
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(status, "time", clock)
    held = _held(monkeypatch, clock, status.CACHE_SECONDS)             # just past its minute
    calls, started, gate = [], threading.Event(), threading.Event()
    monkeypatch.setattr(status, "collect", _slow({"generated_at": "next"}, calls, started, gate))
    first = []
    computing = threading.Thread(target=lambda: first.append(status.cached()))
    computing.start()
    assert started.wait(5) and status._cache["busy"][0] == clock.t
    got = []
    askers = [threading.Thread(target=lambda: got.append(status.cached())) for _ in range(15)]
    for th in askers:
        th.start()
    for th in askers:
        th.join(5)
    assert not any(th.is_alive() for th in askers) and got == [held] * 15    # nobody waited on the computation
    assert len(calls) == 1 and first == []                                   # the one computation, still running
    gate.set()
    computing.join(5)
    assert first == [{"generated_at": "next"}] and len(calls) == 1
    assert status.cached() == {"generated_at": "next"} and status._cache.get("busy") is None and len(calls) == 1


def test_a_stuck_computation_is_taken_over_after_120_s(monkeypatch, warnings_log):
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(status, "time", clock)
    held = _held(monkeypatch, clock, status.CACHE_SECONDS)
    calls, started, gate = [], threading.Event(), threading.Event()
    monkeypatch.setattr(status, "collect", _slow({"generated_at": "late"}, calls, started, gate))
    stuck = []
    first = threading.Thread(target=lambda: stuck.append(status.cached()))
    first.start()
    assert started.wait(5)
    assert status.BUSY_SECONDS == 120
    clock.t += status.BUSY_SECONDS - 1
    assert status.cached() is held and len(calls) == 1                     # 119 s: still its computation, the answer held
    clock.t += 1
    collect, more = _answers()
    monkeypatch.setattr(status, "collect", collect)
    taken = status.cached()                                                # 120 s: this request takes the flag over
    assert taken["n"] == 1 and len(more) == 1 and status._cache["data"] is taken and status._cache.get("busy") is None
    assert len(warnings_log.records) == 1 and "held the flag over 120 s" in warnings_log.lines()[0]
    status._cache["busy"] = (clock.t, object())                            # a later computation holds the flag now
    mine = status._cache["busy"]
    gate.set()
    first.join(5)
    assert stuck == [taken]                                                # the late one keeps the newer answer
    assert status._cache["data"] is taken and status._cache["busy"] is mine   # and leaves the newer flag alone


def test_a_failed_computation_serves_the_answer_held_logs_once_then_503(client, monkeypatch, tmp_path, warnings_log):
    _reset(monkeypatch)
    _ab_paths(monkeypatch, tmp_path)
    clock = _Clock(time.time())
    monkeypatch.setattr(status, "time", clock)
    ok = client.get("/api/v1/meta/status.json")
    first = ok.json()
    real = status.collect

    def broken():
        raise OSError("/data/lapse/secret path and internals")

    monkeypatch.setattr(status, "collect", broken)
    for age in (60, 120, 300, 599):                                       # under 10 minutes: the answer held
        clock.t = status._cache["at"] + age
        r = client.get("/api/v1/meta/status.json")
        assert r.status_code == 200 and r.json()["generated_at"] == first["generated_at"] and r["Cache-Control"] == "public, max-age=60"
        assert client.get("/api/v1/meta/status/").status_code == 200
    assert warnings_log.lines() == ["status figures not computed (OSError); the answer held is served while under 10 minutes old"]
    assert status._cache["failed"] == "OSError" and status._cache.get("busy") is None
    for age in (600, 900, 3600):                                          # 10 minutes and more: never served
        clock.t = status._cache["at"] + age
        j = client.get("/api/v1/meta/status.json")
        assert j.status_code == 503 and j.json() == {"error": "status temporarily unavailable"}
        assert j["Cache-Control"] == "no-store" and j["Access-Control-Allow-Origin"] == "*"
        p = client.get("/api/v1/meta/status/")
        html = p.content.decode()
        assert p.status_code == 503 and p["Cache-Control"] == "no-store" and p["Content-Type"] == "text/html; charset=utf-8"
        assert "<h1>Status temporarily unavailable</h1>" in html and first["generated_at"] not in html
        assert client.get("/api/v1/meta/status/?format=json").status_code == 503
    assert len(warnings_log.records) == 1                                 # logged once, the class name only
    assert "secret" not in "".join(warnings_log.lines()) and "/data" not in "".join(warnings_log.lines())
    monkeypatch.setattr(status, "collect", real)                          # the next computation that works serves again
    again = client.get("/api/v1/meta/status.json")
    assert again.status_code == 200 and again.json()["generated_at"] == status.iso(clock.t) != first["generated_at"]
    assert status._cache.get("failed") is None
    monkeypatch.setattr(status, "collect", broken)                        # a new run of failures is logged once again
    clock.t += status.CACHE_SECONDS
    assert client.get("/api/v1/meta/status.json").json()["generated_at"] == again.json()["generated_at"]
    assert len(warnings_log.records) == 2


def test_a_workers_first_answer_failing_answers_503(client, monkeypatch, warnings_log):
    _reset(monkeypatch)
    monkeypatch.setattr(status, "collect", lambda: {}["missing"])
    j = client.get("/api/v1/meta/status.json")
    assert j.status_code == 503 and j.json() == {"error": "status temporarily unavailable"} and j["Cache-Control"] == "no-store"
    p = client.get("/api/v1/meta/status/")
    assert p.status_code == 503 and "Status temporarily unavailable" in p.content.decode()
    assert status._cache["data"] is None and warnings_log.lines() == [
        "status figures not computed (KeyError); the answer held is served while under 10 minutes old"]


def test_no_answer_ten_minutes_old_is_served_as_current(monkeypatch):
    """A worker that answered nothing for hours holds an answer hours old: the request that finds it computes the next one,
    and a request that comes in meanwhile waits for it instead of getting the old one. Through every age, with
    computations that fail, cached() gives an answer under STALE_SECONDS old or nothing."""
    clock = _Clock(1_800_000_000.0)
    monkeypatch.setattr(status, "time", clock)
    _held(monkeypatch, clock, 2 * 3600)
    calls, started, gate = [], threading.Event(), threading.Event()
    monkeypatch.setattr(status, "collect", _slow({"generated_at": "now"}, calls, started, gate))
    got = []
    computing = threading.Thread(target=lambda: got.append(("computing", status.cached())))
    computing.start()
    assert started.wait(5)
    waiting = threading.Thread(target=lambda: got.append(("waiting", status.cached())))
    waiting.start()
    time.sleep(0.3)
    assert got == [] and waiting.is_alive()                     # it waits: the answer held is two hours old
    gate.set()
    computing.join(5)
    waiting.join(5)
    assert sorted(got) == [("computing", {"generated_at": "now"}), ("waiting", {"generated_at": "now"})] and len(calls) == 1
    # a computation that fails meanwhile: the waiting request gets nothing (503), never the old answer
    _held(monkeypatch, clock, 2 * 3600)
    started, gate = threading.Event(), threading.Event()

    def fails():
        started.set()
        assert gate.wait(10)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(status, "collect", fails)
    got[:] = []
    computing = threading.Thread(target=lambda: got.append(status.cached()))
    computing.start()
    assert started.wait(5)
    waiting = threading.Thread(target=lambda: got.append(status.cached()))
    waiting.start()
    time.sleep(0.3)
    gate.set()
    computing.join(5)
    waiting.join(5)
    assert got == [None, None]
    # every age, computations failing: an answer under STALE_SECONDS old or nothing
    monkeypatch.setattr(status, "collect", lambda: 1 / 0)
    for age in (0, 1, 59, 60, 61, 119, 120, 599, 600, 601, 899, 900, 901, 7200):
        held = _held(monkeypatch, clock, age)
        got = status.cached()
        assert (got is held) == (age < status.STALE_SECONDS) and (got is None) == (age >= status.STALE_SECONDS), age
    assert status.STALE_SECONDS == 600 < 15 * 60


def test_status_json_serves_the_answer_held_while_one_request_computes_the_next(client, monkeypatch, tmp_path):
    _reset(monkeypatch)
    _ab_paths(monkeypatch, tmp_path)
    clock = _Clock(time.time())
    monkeypatch.setattr(status, "time", clock)
    first = client.get("/api/v1/meta/status.json").json()       # the worker's first answer, computed in the request
    assert first["generated_at"] == status.iso(clock.t)
    clock.t += status.CACHE_SECONDS
    calls, started, gate = [], threading.Event(), threading.Event()
    monkeypatch.setattr(status, "collect", _slow(status.collect, calls, started, gate))
    out = []
    computing = threading.Thread(target=lambda: out.append(status.cached()))   # the request that found it old
    computing.start()
    assert started.wait(5)
    for _ in range(3):
        r = client.get("/api/v1/meta/status.json")
        assert r.status_code == 200 and r.json()["generated_at"] == first["generated_at"] and r["Cache-Control"] == "public, max-age=60"
    html = client.get("/api/v1/meta/status/").content.decode()
    assert f"Figures refresh once a minute, the 30-day figures every 10 minutes; this page was generated at {first['generated_at']}." in html
    assert len(calls) == 1
    gate.set()
    computing.join(5)
    now = client.get("/api/v1/meta/status.json").json()
    assert now["generated_at"] == status.iso(clock.t) != first["generated_at"] and len(calls) == 1


def test_a_workers_first_answer_is_computed_once_and_its_other_threads_wait_for_it(monkeypatch):
    _reset(monkeypatch)
    calls, started, gate = [], threading.Event(), threading.Event()
    monkeypatch.setattr(status, "collect", _slow({"generated_at": "first"}, calls, started, gate))
    got = []
    askers = [threading.Thread(target=lambda: got.append(status.cached())) for _ in range(8)]
    for th in askers:
        th.start()
    assert started.wait(5)
    time.sleep(0.2)
    assert len(calls) == 1 and got == []                     # no answer to hold yet: one computes, the others wait
    gate.set()
    for th in askers:
        th.join(5)
    assert got == [{"generated_at": "first"}] * 8 and len(calls) == 1


def test_the_answer_from_the_kept_figures_is_the_same_bytes(client, monkeypatch, tmp_path):
    """Releases AB and AC change when the figures are computed, not what they are. With the clock held, status.json and the
    page built from the kept 30-day figures are the same bytes as when every figure is read fresh (the code of before read
    request_figures over 30 days in every collect()); a minute later only the time fields differ; the fields, their order
    and the headers of an answer are the ones of before."""
    _reset(monkeypatch)
    path, t = _ab_paths(monkeypatch, tmp_path)
    clock = _Clock(t)
    monkeypatch.setattr(status, "time", clock)
    box = status.box_figures(status.paths())
    monkeypatch.setattr(status, "box_figures", lambda p: copy.deepcopy(box))     # free disk and memory move between reads
    scans = []
    real = status.request_figures
    monkeypatch.setattr(status, "request_figures", lambda p, since, **kw: scans.append(round(clock.t - since)) or real(p, since, **kw))
    fresh = client.get("/api/v1/meta/status.json")
    fresh_json = fresh.content
    fresh_html = client.get("/api/v1/meta/status/").content
    assert sorted(scans) == [86400, 30 * 86400]                       # the first answer reads both windows
    assert json.loads(fresh_json)["requests_30d"] == real(path, t - 30 * 86400)   # what the code of before put there
    assert fresh["Content-Type"] == "application/json" and fresh["Cache-Control"] == "public, max-age=60"
    assert fresh["Access-Control-Allow-Origin"] == "*"
    monkeypatch.setattr(status, "_cache", {"at": 0.0, "data": None})   # a new answer; the 30-day figures stay kept
    scans[:] = []
    kept_json = client.get("/api/v1/meta/status.json").content
    kept_html = client.get("/api/v1/meta/status/").content
    assert scans == [86400]                                            # only the 24-hour figures read
    assert kept_json == fresh_json and kept_html == fresh_html         # the same bytes
    d = json.loads(kept_json)
    assert list(d) == STATUS_KEYS and list(d["requests_30d"]) == list(d["requests_24h"]) == FIGURE_KEYS and d["cache_seconds"] == 60
    # a minute later: the request that finds the answer old computes the next one and answers with it; only the time
    # fields differ
    clock.t += status.CACHE_SECONDS + 1
    later = client.get("/api/v1/meta/status.json").json()
    assert later["generated_at"] == status.iso(clock.t) != d["generated_at"] and later["requests_30d"] == d["requests_30d"]

    def without_time(x):
        x = copy.deepcopy(x)
        x.pop("generated_at")
        for k in ("uptime", "uptime_official"):
            x[k].pop("elapsed_minutes")
        return json.dumps(x)

    assert without_time(later) == without_time(d)


# ---------------------------------------------------------------- release AM: the box's own keyed check, the GitHub schedule

KEYED_QUERY = 'GET /api/v1/patent/?q={"patent_id":"10000000"}&f=["patent_id"]'


def _keyed_file(tmp_path, runs, query=KEYED_QUERY, raw=None):
    """the file patentref ops/systemd/keyed_check.py writes (/data/lapse/keyed_check/keyed_check.json on the box)"""
    d = tmp_path / "keyed_check"
    d.mkdir(exist_ok=True)
    (d / "keyed_check.json").write_text(raw if raw is not None else json.dumps({"schema": 1, "query": query, "runs": runs}))
    return str(d / "keyed_check.json")


def test_keyed_check_figures(tmp_path):
    t = time.time()
    x = status.keyed_check_figures(str(tmp_path / "missing.json"), t)
    assert x["configured"] is False and x["last_run"] is None and x["note"] == "no run yet" and x["cadence_minutes"] == 15
    runs = [{"t": status.iso(t - 300), "ok": True, "status": 200, "ms": 84.0, "data_version": "20261201.1", "error": None},
            {"t": status.iso(t - 90000), "ok": False, "status": 503, "ms": 12.0},                     # older than 24 hours
            {"t": status.iso(t - 900), "ok": False, "status": None, "ms": None, "error": "TimeoutError"}]
    x = status.keyed_check_figures(_keyed_file(tmp_path, runs), t)
    assert x["configured"] and x["fresh"] and x["runs_24h"] == 2 and x["failed_24h"] == 1 and x["last_run_age_minutes"] == 5
    assert x["last_run"] == {"t": status.iso(t - 300), "ok": True, "status": 200, "ms": 84.0, "data_version": "20261201.1", "error": None}
    assert x["query"] == KEYED_QUERY and x["note"] == ""
    x = status.keyed_check_figures(_keyed_file(tmp_path, [{"t": status.iso(t - 44 * 60), "ok": True, "status": 200, "ms": 90}]), t)
    assert x["fresh"] is True and x["last_run_age_minutes"] == 44                                     # two runs missed: still fresh
    x = status.keyed_check_figures(_keyed_file(tmp_path, [{"t": status.iso(t - 50 * 60), "ok": True, "status": 200, "ms": 90}]), t)
    assert x["fresh"] is False and x["last_run_age_minutes"] == 50                                    # stale after 45 minutes
    odd = [{"t": status.iso(t - 60), "ok": "yes", "status": "200", "ms": float("nan"), "data_version": "<b>x</b>", "error": "a/b c"}]
    x = status.keyed_check_figures(_keyed_file(tmp_path, odd, query="https://example.com/?k=1"), t)
    assert x["last_run"] == {"t": status.iso(t - 60), "ok": False, "status": None, "ms": None, "data_version": None, "error": None}
    assert x["query"] is None and x["failed_24h"] == 1
    x = status.keyed_check_figures(_keyed_file(tmp_path, [], raw="not json"), t)
    assert x["configured"] is False and x["note"] == "reading unavailable"
    x = status.keyed_check_figures(_keyed_file(tmp_path, []), t)
    assert x["configured"] is True and x["last_run"] is None and x["note"] == "no run yet"


def test_status_page_shows_the_keyed_check_and_the_github_schedule(client, monkeypatch, tmp_path):
    _reset(monkeypatch)
    monkeypatch.setattr(settings, "LAPSE_STATUS_PATHS", {"lapse_data": str(tmp_path), "api_dir": str(tmp_path),
                                                         "backup_journal": str(tmp_path / "bj.jsonl")})
    (tmp_path / "reports").mkdir()
    html = client.get("/api/v1/meta/status/").content.decode()
    sec = html.split('<section class="card" id="keyed-check">', 1)[1].split("</section>", 1)[0]
    assert "<h2>Keyed check from the server</h2>" in sec and "No run on record yet." in sec
    gh = html.split("<h2>External uptime probe (GitHub)</h2>", 1)[1].split("</section>", 1)[0]
    assert "GitHub Actions runs a probe every" not in html and "A GitHub Actions workflow is scheduled every 5 minutes to probe" in gh
    assert "GitHub often runs a scheduled workflow late or skips it" in gh and "The uptime figure comes from UptimeRobot since 2026-10-15 02:57 UTC" in gh
    assert html.index('id="keyed-check"') < html.index("<h2>External uptime probe (GitHub)</h2>")
    t = time.time()
    _keyed_file(tmp_path, [{"t": status.iso(t - 120), "ok": True, "status": 200, "ms": 91.0, "data_version": "20261201.1"}])
    _reset(monkeypatch)
    html = client.get("/api/v1/meta/status/").content.decode()
    sec = html.split('<section class="card" id="keyed-check">', 1)[1].split("</section>", 1)[0]
    assert '<span class="pill ok">pass</span>' in sec and "HTTP 200 in 91.0 ms, data 20261201.1" in sec and "Last 24 h: 1 run, 0 failed." in sec
    assert "stale" not in sec and "every 15 minutes on a timer of its own" in sec and "patent_id" in sec
    d = client.get("/api/v1/meta/status.json").json()
    assert list(d) == STATUS_KEYS and d["keyed_check"]["last_run"]["ok"] is True and d["keyed_check"]["fresh"] is True
    assert d["keyed_check"]["cadence_minutes"] == 15 and d["keyed_check"]["runs_24h"] == 1 and d["state"][0] == "ok"
    assert d["uptime"]["schedule_note"].startswith("scheduled every 5 minutes; GitHub often runs the probe late or skips it")
    assert list(d["uptime"])[:3] == ["clock_start", "cadence_minutes", "schedule_note"]
    text = client.get("/api/v1/meta/status.json").content.decode()
    for banned in (str(tmp_path), "keyed_check.json", "test_api_key", "X-Api-Key"):
        assert banned not in text, banned
    _keyed_file(tmp_path, [{"t": status.iso(t - 120), "ok": False, "status": 503, "ms": 40.0}])
    _reset(monkeypatch)
    sec = client.get("/api/v1/meta/status/").content.decode().split('id="keyed-check">', 1)[1].split("</section>", 1)[0]
    assert '<span class="pill err">fail</span>' in sec and "HTTP 503 in 40.0 ms" in sec and "Last 24 h: 1 run, 1 failed." in sec
    assert client.get("/api/v1/meta/status.json").json()["state"][0] == "ok"   # the keyed check is shown, it does not set the state
