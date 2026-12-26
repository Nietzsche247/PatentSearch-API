
"""Release AU: the maintenance fee report (the renewal report). POST and GET /api/v1/renewal/ (API/lapse_renewal.py), the
pages /renewal/ and /renewal/example/ (lapse_accounts/renewal_page.py) and the record page's fee block, over the fixture of
test_lapse_group.py with the stored lapse group of release AP written by the same code the weekly build runs
(test_ap_lapse_search.write_stored). The engine is lapse.renewal from a patentref checkout (LAPSE_REPO_DIR), as the status
engine is.

What is pinned: the answer's shape and its facts for a patent in force, a lapsed one, a design and numbers the data lacks;
the fee amounts at each entity size with the surcharge; the CSV; the free limits (10 counted patents a report, 250 numbers
read, 5 reports a day per account, a refused or failed report gives its day's slot back, keys without an account have no
daily count); the price as one settings value; the 501 on data without the stored group; the peer line; the record page's
block with no key; the pages, their CSP and the wording rule over every word the report, the pages and the script write.

  python -m pytest lapse_accounts/tests/test_au_renewal.py -q -p no:cacheprovider
"""
import csv
import io
import json
import re
import sqlite3
import uuid
from pathlib import Path

import pytest
from django.conf import settings

from API import lapse_record, lapse_renewal, lapse_wording
from lapse_accounts.tests.test_ap_lapse_search import _close_thread_connections, write_stored
from lapse_accounts.tests.test_lapse_group import lapse_env  # noqa: F401  (a fixture)

TODAY = "2026-10-08"
FEE_AS_OF = "2026-10-05"
TEMPLATES = Path(__file__).resolve().parents[1] / "templates" / "lapse_accounts"


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    """Room for many requests on the tests' Free keys (5 a month in conftest.py), the report's date pinned, and the
    connections of the last test closed (Windows keeps a file open while a connection holds it)."""
    monkeypatch.setattr(settings, "LAPSE_FREE_MONTHLY_LIMIT", 100000, raising=False)
    monkeypatch.setattr(settings, "LAPSE_FREE_MINUTE_LIMIT", 100000, raising=False)
    monkeypatch.setattr(settings, "LAPSE_IP_PER_MINUTE", 100000, raising=False)
    monkeypatch.setattr(lapse_renewal, "today", lambda: TODAY)
    from lapse_accounts import renewal_page

    renewal_page._example.update(key=None, body=None)
    _close_thread_connections()
    yield
    _close_thread_connections()


def mint(client, token_factory):
    """A fresh account with a fresh Free key, from an address of its own (the sign-up route's per-address rate is shared
    with the rest of the run)."""
    sub = str(uuid.uuid4())
    token = token_factory(sub=sub, email=f"user-{sub[:8]}@d{sub[:8]}.example.test")
    addr = f"10.{uuid.uuid4().int % 200 + 20}.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250 + 1}"
    r = client.post("/api/v1/meta/keys/", data=json.dumps({"terms_version": settings.LAPSE_TERMS_VERSION}),
                    content_type="application/json", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR=addr)
    assert r.status_code == 201, r.content
    return r.json()["api_key"]


@pytest.fixture
def stored_env(lapse_env):  # noqa: F811
    write_stored(lapse_env)
    con = sqlite3.connect(lapse_env["catalog"])
    con.execute("INSERT OR REPLACE INTO meta VALUES ('fee_events_newest', ?)", (FEE_AS_OF,))
    con.commit()
    con.close()
    _close_thread_connections()
    return lapse_env


def post(client, key, patents, **extra):
    body = dict({"patents": patents}, **extra)
    return client.post("/api/v1/renewal/", data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=key)


def R():
    mod = lapse_renewal.renewal_module()
    assert mod is not None, "lapse.renewal is not importable from the patentref checkout"
    return mod


def wording_clean(text):
    return lapse_wording.check_banned(text) == [] and R().banned_words(text) == []


# ---------------------------------------------------------------- the answer

def test_the_report_needs_a_key(client, stored_env):
    assert client.post("/api/v1/renewal/", data=json.dumps({"patents": "10000364"}), content_type="application/json").status_code == 403
    assert client.get("/api/v1/renewal/", {"patents": "10000364"}).status_code == 403


def test_the_report_of_a_patent_in_force_a_lapsed_one_a_design_and_unknown_numbers(client, token_factory, stored_env):
    key = mint(client, token_factory)
    r = post(client, key, "US 10,000,364 B2; 8087108, D500396 RE99999 junk 8087108")
    assert r.status_code == 200, (r.status_code, r.get("X-Status-Reason"))
    assert r["Content-Type"] == "application/json" and r["Cache-Control"] == "private, max-age=60"
    b = r.json()
    assert b["error"] is False and b["report"] == "maintenance_fees" and b["data_version"] == "20261006.2"
    assert b["as_of"] == "2026-10-06" and b["fee_record_as_of"] == FEE_AS_OF and b["report_date"] == TODAY
    fs = b["fee_schedule"]
    assert fs["effective_from"] == "2025-01-19" and fs["status"] == "official page recheck pending"
    assert fs["url"] == "https://www.uspto.gov/learning-and-resources/fees-and-payment/uspto-fee-schedule"
    assert b["input"] == {"patents_read": 4, "repeated": 1, "unread": ["JUNK"], "unread_count": 1, "counted": 2,
                          "not_counted": ["D500396", "RE99999"]}
    assert b["limits"] == {"free_patents": 10, "free_reports_a_day": 5, "price_usd": 20,
                           "priced_patents": {"from": 11, "to": 250}, "paid_reports": "not open yet"}
    rows = {x["patent_id"]: x for x in b["rows"]}
    assert [x["patent_id"] for x in b["rows"]] == ["10000364", "8087108", "D500396", "RE99999"]
    a = rows["10000364"]
    assert a["status"] == "active" and a["counted"] is True and a["permalink"] == "http://testserver/p/10000364?v=20261006.2"
    assert a["links"]["uspto_patent_center"] == "https://patentcenter.uspto.gov/applications?patentNumber=10000364"
    w = {x["fee"]: x for x in a["windows"]}
    assert (w["3.5"]["record"], w["3.5"]["paid_on"], w["3.5"]["entity"]) == ("paid", "2021-07-01", "undiscounted")
    assert (w["7.5"]["record"], w["7.5"]["paid_on"], w["7.5"]["entity"]) == ("paid", "2025-10-10", "small")
    assert w["11.5"]["record"] == "not_open" and w["11.5"]["due_from"] == "2029-06-19" and w["11.5"]["due_by"] == "2029-12-19"
    for fee, amounts in (("3.5", (2150.0, 860.0, 430.0)), ("7.5", (4040.0, 1616.0, 808.0)), ("11.5", (8280.0, 3312.0, 1656.0))):
        am = w[fee]["amount"]
        assert (am["undiscounted"], am["small"], am["micro"]) == amounts
        assert (am["surcharge"]["undiscounted"], am["surcharge"]["small"], am["surcharge"]["micro"]) == (540.0, 216.0, 108.0)
    nf = a["next_fee"]
    assert (nf["fee"], nf["entity"], nf["amount"], nf["amount_with_surcharge"]) == ("11.5", "small", 3312.0, 3528.0)
    assert a["entity_on_file"] == "small" and a["display"]["next_fee"] == nf["text"]
    f = rows["8087108"]
    assert f["status"] == "expired_fee_nonpayment" and f["lapse"] == {"expired_on": "2016-01-03", "missed_fee": "3.5",
                                                                      "recorded_on": "2016-01-03"}
    assert f["reinstatement"]["possible"] == "unknown" and "37 CFR 1.378" in f["reinstatement"]["text"]
    fw = {x["fee"]: x for x in f["windows"]}
    assert fw["3.5"]["record"] == "not_paid" and fw["3.5"]["grace_end"] == "2016-01-04"
    assert fw["7.5"]["record"] == "not_owed" and f["next_fee"] is None
    assert rows["D500396"]["note"] == "The data in service has no patent with this number." and rows["D500396"]["counted"] is False
    assert rows["RE99999"]["found"] is False
    assert b["totals"]["by_status"] == {"active": 1, "expired_fee_nonpayment": 1} and b["totals"]["counted"] == 2
    assert b["summary"].startswith("4 numbers read, 2 counted toward the limit of 10 utility or reissue patents. 1 repeated number")
    assert "In force: 1; Expired for an unpaid maintenance fee: 1." in b["summary"]
    assert b["export"]["columns"] == list(R().EXPORT_COLUMNS) and len(b["export"]["rows"]) == 4
    assert r["X-Renewal-Reports-Left-Today"] == "4"
    assert wording_clean(lapse_renewal.own_words(b))


def test_the_csv_is_one_row_per_patent(client, token_factory, stored_env):
    key = mint(client, token_factory)
    r = client.get("/api/v1/renewal/", {"patents": "10000364,8087108", "output": "csv"}, HTTP_X_API_KEY=key)
    assert r.status_code == 200 and r["Content-Type"] == "text/csv; charset=utf-8"
    assert r["Content-Disposition"] == 'attachment; filename="patentref-renewal-20261006.2.csv"'
    text = r.content.decode("utf-8")
    assert "\r\n" in text
    got = list(csv.reader(io.StringIO(text)))
    assert got[0] == list(R().EXPORT_COLUMNS) and len(got) == 3
    one = dict(zip(got[0], got[1]))
    assert one["patent_id"] == "10000364" and one["fee_11_5_small_usd"] == "3312.00" and one["next_fee_amount_usd"] == "3312.00"
    assert one["record_url"] == "http://testserver/p/10000364?v=20261006.2" and one["fee_record_as_of"] == FEE_AS_OF


def test_refusals_keep_the_upstream_shape(client, token_factory, stored_env):
    key = mint(client, token_factory)
    for body, words in (({"patents": "10000364", "search": "x"}, "Unknown field 'search'"),
                        ({"patents": "10000364", "output": "pdf"}, "'output' must be json or csv"),
                        ({"patents": ""}, "Send 'patents'"), ({"patents": "nothing here"}, "No patent number could be read")):
        r = client.post("/api/v1/renewal/", data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=key)
        assert r.status_code == 400 and r.json() == {"error": True} and r["X-Status-Reason-Code"] == "ERR_Q", body
        assert words in r["X-Status-Reason"], (body, r["X-Status-Reason"])
    r = client.post("/api/v1/renewal/", data="[1]", content_type="application/json", HTTP_X_API_KEY=key)
    assert r.status_code == 400


# ---------------------------------------------------------------- the limits while reports have no charge

def test_the_patent_limit_counts_utility_and_reissue_patents_the_data_holds(client, token_factory, stored_env, monkeypatch):
    key = mint(client, token_factory)
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_FREE_PATENTS", 2, raising=False)
    r = post(client, key, "10000364 8087108 D500396 PP12345 11111111")   # 2 counted: a design, a plant and an unknown number are not
    assert r.status_code == 200 and r.json()["input"]["counted"] == 2
    r = post(client, key, "10000364 8087108 6671888")
    assert r.status_code == 400 and r["X-Status-Reason-Code"] == "ERR_Q"
    assert r["X-Status-Reason"] == ("A report with no charge takes up to 2 utility or reissue patents; this list has 3. Reports of 3 to "
                                    "250 patents will cost 20 USD a report once paid reports open; they are not open yet.")
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_PRICE_USD", 35, raising=False)   # the price is one settings value
    r = post(client, key, "10000364 8087108 6671888")
    assert "will cost 35 USD a report" in r["X-Status-Reason"]
    assert "35 USD a report" in client.get("/renewal/").content.decode("utf-8")
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_PAID_MAX", 3, raising=False)
    r = post(client, key, "1000001 1000002 1000003 1000004")
    assert r.status_code == 400 and r["X-Status-Reason"] == "At most 3 patent numbers in one report; this list has 4"


def test_five_reports_a_day_per_account_and_the_slot_given_back(client, token_factory, stored_env, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_FREE_PER_DAY", 2, raising=False)
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_FREE_PATENTS", 1, raising=False)
    key = mint(client, token_factory)
    assert post(client, key, "10000364 8087108").status_code == 400       # over the patent limit: its slot is given back
    assert post(client, key, "", ).status_code == 400                     # refused before a slot is taken
    r = post(client, key, "10000364")
    assert r.status_code == 200 and r["X-Renewal-Reports-Left-Today"] == "1"
    r = post(client, key, "8087108")
    assert r.status_code == 200 and r["X-Renewal-Reports-Left-Today"] == "0"
    r = post(client, key, "10000364")
    assert r.status_code == 429 and int(r["Retry-After"]) >= 1
    assert r["X-Status-Reason"] == ("Up to 2 renewal reports a day per account while reports have no charge; the count starts "
                                    "again at 00:00 UTC.")
    assert r.json()["detail"].startswith("Request was throttled.")
    other = mint(client, token_factory)                                   # another account has its own count
    assert post(client, other, "10000364").status_code == 200


def test_a_key_without_an_account_has_no_daily_count(stored_env, monkeypatch):
    from types import SimpleNamespace

    from lapse_accounts import throttling

    monkeypatch.setattr(throttling, "_key_subject", lambda request: ("key:abc123", False, None))
    assert lapse_renewal._day_reserve(SimpleNamespace(META={})) == (None, None)
    monkeypatch.setattr(throttling, "_key_subject", lambda request: (None, False, None))
    assert lapse_renewal._day_reserve(SimpleNamespace(META={})) == (None, None)


def test_501_on_data_without_the_stored_group_and_no_fee_block(client, token_factory, lapse_env):  # noqa: F811
    key = mint(client, token_factory)
    r = post(client, key, "10000364")
    assert r.status_code == 501 and r["X-Status-Reason-Code"] == "ERR_NOT_IMPLEMENTED" and "stored fee windows" in r["X-Status-Reason"]
    page = client.get("/p/10000364").content.decode("utf-8")
    assert 'id="fees"' not in page and "_renewal" not in page
    r = post(client, key, "10000364")   # the 501 gave its day's slot back: the count is untouched
    assert r.status_code == 501


def test_the_peer_line_from_the_peer_table(client, token_factory, stored_env):
    con = sqlite3.connect(stored_env["catalog"])
    for c in ("cpc TEXT", "assignee TEXT", "assignee_type TEXT"):
        con.execute(f"ALTER TABLE catalog ADD COLUMN {c}")
    con.execute("UPDATE catalog SET cpc = 'G02B1/04;C08L33/12', assignee = 'Lens Works', assignee_type = 'company' WHERE id = 'US10000364'")
    con.execute(R().PEER_DDL)
    con.executemany("INSERT INTO fee_peer_rates VALUES (?,?,?,?,?,?,?,?,?,?)", [
        ("subclass_owner", "G02B", "company", 3.5, 2019, 2021, 500, 450, 20, 3),
        ("subclass", "G02B", "", 7.5, 2015, 2017, 90, 70, 2, 1),
        ("class", "G02", "", 7.5, 2015, 2017, 300, 240, 5, 2)])
    con.commit()
    con.close()
    _close_thread_connections()
    key = mint(client, token_factory)
    r = post(client, key, "10000364")
    assert r.status_code == 200
    row = r.json()["rows"][0]
    w = {x["fee"]: x for x in row["windows"]}
    assert row["owner_at_grant"] == "Lens Works" and row["owner_type"] == "company"
    assert w["3.5"]["peers"]["text"] == ("Similar patents: of 500 patents granted in 2019 to 2021 with lead CPC subclass G02B and a "
                                         "company as owner at grant that reached the 3.5-year fee, 450 (90 of every 100) paid it.")
    assert w["7.5"]["peers"]["group"]["level"] == "class" and w["7.5"]["peers"]["paid_per_100"] == 80
    assert w["11.5"]["peers"] is None
    one = dict(zip(r.json()["export"]["columns"], r.json()["export"]["rows"][0]))
    assert one["fee_3_5_peer_reached"] == "500" and one["fee_3_5_peer_group"] == "G02B, company, grants of 2019 to 2021"


# ---------------------------------------------------------------- the record page's block and the pages

def test_the_record_page_shows_the_fee_block_without_a_key(client, stored_env):
    r = client.get("/p/8087108")
    assert r.status_code == 200
    page = r.content.decode("utf-8")
    assert '<h2 id="fees">Maintenance fees</h2>' in page and '<a href="#fees">Maintenance fees</a>' in page
    assert f"From the USPTO maintenance fee record as of {FEE_AS_OF}" in page
    assert "Not paid. The patent expired on 2016-01-03 at the end of the grace period" in page
    assert "Undiscounted (large) entity 2,150.00 USD, small entity 860.00 USD, micro entity 430.00 USD" in page
    assert '<a href="/renewal/">maintenance fee report</a>' in page
    own = lapse_record.own_text(page)
    assert wording_clean(own), (lapse_wording.check_banned(own), R().banned_words(own))
    page = client.get("/p/10000364").content.decode("utf-8")
    assert "11.5-year fee: payable without the surcharge from 2029-06-19 through 2029-12-19" in page


def test_the_page_and_its_example(client, stored_env, monkeypatch):
    r = client.get("/renewal/")
    assert r.status_code == 200 and "script-src 'sha256-" in r["Content-Security-Policy"]
    page = r.content.decode("utf-8")
    assert "<h1>Maintenance fee report for US patents</h1>" in page and 'id="rn-form"' in page and 'id="rn-result"' in page
    assert ("Up to 10 patents: no charge, 5 reports a day per account. 11 to 250 patents: 20 USD a report, once paid reports "
            "open.") in page
    assert client.post("/renewal/").status_code == 405
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_EXAMPLE", ["10000364", "8087108", "D500396"], raising=False)
    r = client.get("/renewal/example/")
    assert r.status_code == 200 and r["Cache-Control"] == "public, max-age=300"
    page = r.content.decode("utf-8")
    assert '<article class="rn-card" id="rn-10000364">' in page and '<article class="rn-card" id="rn-8087108">' in page
    assert '<script id="rn-example" type="application/json">' in page
    assert "3 numbers read, 2 counted toward the limit of 10" in page
    for p in (client.get("/renewal/").content.decode("utf-8"), page):
        own = lapse_record.own_text(p)
        assert wording_clean(own), (lapse_wording.check_banned(own), R().banned_words(own))
        assert chr(0x2014) not in p
    # the script's own words (its strings and comments; the pages' words are checked as rendered above), and no BOM anywhere
    js = (TEMPLATES / "_renewal.js").read_text(encoding="utf-8")
    words = " ".join(re.findall(r'"((?:[^"\\]|\\.)*)"', js) + re.findall(r"/\*.*?\*/", js, re.S))
    assert "Building the report." in words and wording_clean(words), R().banned_words(words)
    for name in ("_renewal.js", "renewal.html", "_renewal_card.html", "_renewal.css"):
        assert not (TEMPLATES / name).read_bytes().startswith(b"\xef\xbb\xbf"), name


def test_the_example_says_so_when_it_cannot_be_built(client, lapse_env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "LAPSE_RENEWAL_EXAMPLE", ["10000364"], raising=False)
    r = client.get("/renewal/example/")
    assert r.status_code == 503 and r["Cache-Control"] == "no-store"
    assert "The example report cannot be built right now." in r.content.decode("utf-8")
