"""Release AS (PatentRef 1.33.0): the record pages /p/<patent_id>/ for search engines (the crawl of 2026-12-23): their own per-IP
rate (lapse_accounts/throttling.py PageThrottle, 240 a minute) in place of the account endpoints' 30, the site's own 429 page with
Retry-After past it, and rel="nofollow" on the page's links to the API's data paths, which answer 403 without a key.

  python -m pytest lapse_accounts/tests/test_as_record_pages.py -q -p no:django
"""
import re
from pathlib import Path

import pytest
from django.http import HttpResponse

from API import lapse_views
from lapse_accounts import abuse, throttling
from lapse_accounts.models import WindowCount

TEMPLATE = Path(throttling.__file__).resolve().parent / "templates" / "lapse_accounts" / "record.html"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    abuse.reset_caches()
    WindowCount.objects.all().delete()
    monkeypatch.setattr(throttling, "timer", lambda: 1_900_000_000.0 + 5)   # one clock minute for the whole test
    monkeypatch.setattr(lapse_views.RecordPage, "get", lambda self, request, pk, format=None: HttpResponse("record page " + pk))
    yield


def test_the_record_pages_have_a_rate_of_their_own():
    t = throttling.PageThrottle()
    assert (t.num_requests, t.duration) == (240, 60) and t.scope == "page"
    assert throttling.MetaThrottle().num_requests == 30   # the account endpoints keep theirs


def test_past_the_rate_the_sites_own_429_page(client, monkeypatch):
    monkeypatch.setattr(throttling.PageThrottle, "THROTTLE_RATES", {**throttling.PageThrottle.THROTTLE_RATES, "page": "5/m"})
    codes = [client.get(f"/p/1000000{i % 3}/", REMOTE_ADDR="203.0.113.40", HTTP_ACCEPT="text/html").status_code for i in range(6)]
    assert codes == [200] * 5 + [429]
    r = client.get("/p/10000000/", REMOTE_ADDR="203.0.113.40", HTTP_ACCEPT="text/html,application/xhtml+xml")
    h = r.content.decode("utf-8")
    assert r.status_code == 429 and r["Content-Type"] == "text/html; charset=utf-8" and 1 <= int(r["Retry-After"]) <= 61
    assert "Too many requests" in h and f"Try again in {r['Retry-After']} seconds." in h and '<html lang="en"' in h
    assert "rest_framework" not in h and "format=api" not in h and r["X-Robots-Tag"] == "noindex"
    # another address has its own minute; the account endpoints' counter is another one
    assert client.get("/p/10000000/", REMOTE_ADDR="203.0.113.41").status_code == 200
    assert WindowCount.objects.filter(subject="ip:203.0.113.40", win__startswith="meta:").count() == 0
    assert client.get("/api/v1/meta/", REMOTE_ADDR="203.0.113.40").status_code == 200


def test_thirty_one_pages_in_a_minute_are_all_served(client):
    """What a crawler met before release AS: the 31st page of a minute answered 429."""
    assert {client.get(f"/p/1000000{i % 3}/", REMOTE_ADDR="198.51.100.77").status_code for i in range(40)} == {200}


def test_the_links_to_the_data_paths_carry_nofollow():
    t = TEMPLATE.read_text(encoding="utf-8")
    links = re.findall(r'<a\b[^>]*href="/api/v1/(?!meta/)[^"]*"[^>]*>', t)
    assert len(links) == 5, links   # the four links of Get this as data and the citations list
    assert all('rel="nofollow"' in a for a in links), [a for a in links if 'rel="nofollow"' not in a]
    # the sign-up page and the build facts (both answer without a key) stay plain links
    assert '<a href="/api/v1/meta/signup/">Get a free key</a>' in t and '<a href="/api/v1/meta/">' in t
