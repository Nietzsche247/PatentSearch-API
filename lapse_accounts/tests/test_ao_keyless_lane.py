"""Release AO (PatentRef 1.32.0): the hosted MCP server's keyless lane (lapse_accounts/keyless_lane.py), its answers left out
of the figures like the service's own requests, and the Agents page's section on the hosted endpoint.

  python -m pytest lapse_accounts/tests/test_ao_keyless_lane.py -q -p no:cacheprovider
"""
import json
import re
import sqlite3
import time

import pytest
from django.test import Client, RequestFactory

from API import lapse_wording
from lapse_accounts import keyless_lane, requestlog, site_pages, status
from lapse_accounts.models import MonthlyUsage

Q = json.dumps({"patent_id": "10000000"})
LANE = {"HTTP_X_PATENTREF_KEYLESS": "mcp"}
DASHES = (chr(0x2014), chr(0x2013))   # the em and en dash


@pytest.fixture(autouse=True)
def windows():
    """The throttles' window counters as each test found them: this file's requests do not use up the per-address windows the
    tests after it count on (all come from 127.0.0.1)."""
    from lapse_accounts.models import WindowCount

    kept = list(WindowCount.objects.all())
    yield
    WindowCount.objects.all().delete()
    WindowCount.objects.bulk_create(kept)


@pytest.fixture
def settings(monkeypatch):
    """django.conf.settings with changes undone after the test (the suite runs without pytest-django)."""
    from django.conf import settings as dj

    class S:
        def __setattr__(self, name, value):
            monkeypatch.setattr(dj, name, value, raising=False)

    return S()


def patents(c, size=1, **extra):
    return c.get("/api/v1/patent/", {"q": Q, "o": json.dumps({"size": size}), "f": json.dumps(["patent_id", "patent_title"])}, **extra)


# ---------------------------------------------------------------- the lane

def test_the_lane_answers_the_hosted_servers_keyless_call_from_the_box():
    c = Client()   # REMOTE_ADDR 127.0.0.1: the box itself
    r = patents(c, **LANE)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["patents"][0]["patent_id"] == "10000000"
    assert r["X-Data-Version"]   # every answer carries the data version, the lane's too


def test_without_the_header_or_from_the_web_servers_network_it_is_the_usual_403():
    assert patents(Client()).status_code == 403
    r = patents(Client(REMOTE_ADDR="172.18.0.2"), **LANE)   # the shared Caddy's container: the header is ignored
    assert r.status_code == 403
    r = patents(Client(REMOTE_ADDR="203.0.113.9"), **LANE)
    assert r.status_code == 403


@pytest.mark.parametrize("make, reason", [
    (lambda c: patents(c, size=11, **LANE), "o.size from 1 to 10"),
    (lambda c: c.get("/api/v1/patent/", {"q": Q}, **LANE), "o.size from 1 to 10"),
    (lambda c: c.get("/api/v1/patent/", {"q": Q, "o": "{not json"}, **LANE), "o as JSON"),
    (lambda c: patents(c, HTTP_X_API_KEY="abcd1234.secret", **LANE), "takes no key"),
    (lambda c: patents(c, HTTP_AUTHORIZATION="Bearer x", **LANE), "takes no key"),
    (lambda c: c.post("/api/v1/patent/", data="{}", content_type="application/json", **LANE), "GET only"),
    (lambda c: c.get("/api/v1/structure/claims/10000000/", **LANE), "answers /api/v1/lapse/status/"),
    (lambda c: c.get("/api/v1/lapse/similar", {"text": "a laser", "n": "11"}, **LANE), "n at most 10"),
    (lambda c: c.get("/api/v1/g_claim/", {"q": Q}, **LANE), "answers /api/v1/lapse/status/"),
])
def test_a_lane_request_outside_its_rules_answers_400_and_runs_nothing(make, reason):
    r = make(Client())
    assert r.status_code == 400 and r["X-Status-Reason-Code"] == "ERR_Q" and reason in r["X-Status-Reason"], (r.status_code, r.get("X-Status-Reason"))


def test_the_three_paths_and_their_small_pages_are_the_lane_s_whole_rule():
    rf = RequestFactory()
    ok = [rf.get("/api/v1/lapse/status/10000000/"), rf.get("/api/v1/lapse/status/D872010"),
          rf.get("/api/v1/lapse/similar", {"text": "x", "n": "10"}), rf.get("/api/v1/lapse/similar", {"text": "x", "n": "3"}),
          rf.get("/api/v1/patent/", {"q": Q, "o": json.dumps({"size": 10})}), rf.get("/api/v1/patent", {"q": Q, "o": json.dumps({"size": 1})})]
    assert [keyless_lane.why_not(r) for r in ok] == [""] * len(ok)
    assert keyless_lane.why_not(rf.get("/api/v1/lapse/similar", {"text": "x"}))   # no n: the API's default 20 is past the lane's 10
    assert keyless_lane.why_not(rf.get("/api/v1/lapse/status/10000000/extra/"))
    assert keyless_lane.LANE_MAX_ROWS == 10


def test_the_lane_meters_no_account_and_reserves_no_month(user_key):
    before = MonthlyUsage.objects.count(), sum(m.count for m in MonthlyUsage.objects.all())
    for _ in range(3):
        assert patents(Client(), **LANE).status_code == 200
    after = MonthlyUsage.objects.count(), sum(m.count for m in MonthlyUsage.objects.all())
    assert before == after


# ---------------------------------------------------------------- not usage: the figures leave the lane out

def test_the_request_log_writes_the_lanes_prefix_and_own_names_it(monkeypatch):
    rows = []
    monkeypatch.setattr(requestlog.writer, "add", lambda row, srow=None, ckey=None: rows.append(row))
    monkeypatch.setattr(requestlog, "enabled", lambda: True)
    rf = RequestFactory()

    def lane_view(request):
        setattr(request, keyless_lane.MARK, True)
        from django.http import HttpResponse
        return HttpResponse(b"{}")

    mw = requestlog.RequestLogMiddleware(lane_view)
    mw(rf.get("/api/v1/patent/"))
    mw2 = requestlog.RequestLogMiddleware(lambda request: __import__("django.http").http.HttpResponse(b"{}"))
    mw2(rf.get("/api/v1/patent/", HTTP_X_API_KEY="abcd1234.secret"))
    assert [r[3] for r in rows] == [keyless_lane.KEYLESS_PREFIX, "abcd1234"]
    assert status.own_key_rules()["keyless"] == {keyless_lane.KEYLESS_PREFIX}
    status._own_cache["at"] = 0.0
    assert keyless_lane.KEYLESS_PREFIX in status.own_key_prefixes()
    assert not re.fullmatch(r"[A-Za-z0-9]+", keyless_lane.KEYLESS_PREFIX)   # no key prefix can be it


def test_the_status_figures_leave_the_lane_out_like_the_own_keys(tmp_path):
    path = tmp_path / "usage.sqlite3"
    con = requestlog.connect(str(path))
    now = time.time()
    con.executemany("INSERT INTO request_log VALUES (?,?,?,?,?,?)", [
        (now, 200, 5.0, keyless_lane.KEYLESS_PREFIX, "/api/v1/patent/", "GET"),
        (now, 200, 5.0, keyless_lane.KEYLESS_PREFIX, "/api/v1/lapse/status/10000000/", "GET"),
        (now, 200, 5.0, "abcd1234", "/api/v1/patent/", "GET"),
    ])
    con.commit()
    con.close()
    status._own_cache["at"] = 0.0
    f = status.request_figures(str(path), now - 60)
    assert f["requests"] == 1 and f["ok"] == 1 and f["own_requests"] == 2


def test_the_client_counts_count_the_lane_as_own(monkeypatch, settings):
    settings.LAPSE_CLIENT_COUNTS = True
    status._own_cache["at"] = 0.0
    rf = RequestFactory()
    key = requestlog.client_key(time.time(), "/api/v1/patent/", keyless_lane.KEYLESS_PREFIX,
                                rf.get("/api/v1/patent/", HTTP_USER_AGENT="patentref-mcp/0.7.0 (hosted)"))
    assert key[1:] == ("data", "own")


# ---------------------------------------------------------------- the Agents page: Connect by URL

def visible(h):
    import html as _h

    body = h.split("<body", 1)[1]
    body = re.sub(r"<(script|style)\b.*?</\1>", " ", body, flags=re.S)
    body = re.sub(r"</?(code|a|strong|em)\b[^>]*>", "", body)   # inline tags: no space of their own
    return " ".join(_h.unescape(re.sub(r"<[^>]+>", " ", body)).split())


def test_the_agents_page_connects_by_url_with_the_numbers_of_the_config(tmp_path, settings):
    conf = tmp_path / "hosted.json"
    conf.write_text(json.dumps({"keyless": {"per_session_day": 4, "per_address_day": 6, "per_platform_day": 1200, "all_day": 3000},
                                "platforms": {"claude": ["160.79.104.0/21"], "chatgpt": []}}))
    settings.LAPSE_MCP_HOSTED_CONFIG = str(conf)
    h = Client().get("/agents/").content.decode("utf-8")
    v = visible(h)
    assert re.search(r'<h2 id="ag-url-h">Connect by URL</h2>', h)
    assert (f"PatentRef runs patentref-mcp {site_pages.MCP_RELEASE} for everyone at https://patentref.io/mcp over streamable HTTP: an MCP client that "
            "connects by URL needs no install. Send your key in the X-Api-Key header, or as Authorization: Bearer followed by the "
            "key;") in v
    assert site_pages.HOSTED_CLAUDE_CODE in v
    assert ("Without a key, check_patent_status, similar_patents and search_patents answer on a small keyless allowance: 6 answers "
            "a UTC day per client address, or 4 per MCP session for calls from the Claude and ChatGPT platforms, whose users share "
            "a few addresses, within 1,200 a day per platform and 3,000 a day for all keyless callers together; search_patents "
            "gives 10 rows at most and similar_patents 10.") in v
    assert "record_url" in v and "data_version" in v
    assert not lapse_wording.check_banned(v) and not any(d in h for d in DASHES)
    assert site_pages.MCP_RELEASE in site_pages.PYPI_RELEASES


def test_without_the_config_the_page_names_no_numbers(tmp_path, settings):
    settings.LAPSE_MCP_HOSTED_CONFIG = str(tmp_path / "absent.json")
    v = visible(Client().get("/agents/").content.decode("utf-8"))
    assert "answer on a small keyless allowance, a few answers a day per client." in v
    assert "UTC day per client address" not in v
    (tmp_path / "bad.json").write_text(json.dumps({"keyless": {"per_address_day": "six"}}))
    settings.LAPSE_MCP_HOSTED_CONFIG = str(tmp_path / "bad.json")
    assert site_pages.hosted_allowance() is None


def test_the_page_reads_the_numbers_again_when_the_file_changes(tmp_path, settings):
    conf = tmp_path / "hosted.json"
    conf.write_text(json.dumps({"keyless": {"per_address_day": 6}}))
    settings.LAPSE_MCP_HOSTED_CONFIG = str(conf)
    assert site_pages.hosted_allowance()["per_address_day"] == "6"
    time.sleep(0.01)
    conf.write_text(json.dumps({"keyless": {"per_address_day": 12, "all_day": 1500}}))
    got = site_pages.hosted_allowance()
    assert got["per_address_day"] == "12" and got["all_day"] == "1,500" and got["per_session_day"] == "5"


def test_the_sqlite_of_the_lane_is_never_named_on_a_page():
    assert keyless_lane.KEYLESS_PREFIX not in Client().get("/agents/").content.decode("utf-8")
    with sqlite3.connect(":memory:") as con:
        con.execute("select 1")
