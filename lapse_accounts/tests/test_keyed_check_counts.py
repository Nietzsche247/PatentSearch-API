"""Release AM (PatentRef 1.30.0; the coordinator's rule of 2026-12-05): the keyed check from the server (patentref
ops/systemd/keyed_check.py, every 15 minutes on patentref-keyed-check.timer, 96 runs a day) sends one query with the operator key,
the key in the file that LAPSE_API_KEY_FILE names (/data/api/test_api_key.txt on the box; lapse_tools/create_test_key.py mints it
with no account), and the User-Agent patentref-keyed-check/1.0. Its calls spend no monthly cap and no figure counts them:

  - the monthly cap: a key without an account has none. metering.subject_for_prefix gives it monthly_limit None, and
    throttling.MonthlyKeyThrottle reserves its count with ratelimit.bump, for which a limit of None is no limit; the per-minute
    rule still applies (45), which one call every 15 minutes never nears. Below: the keyed check's query, sent past the Free
    plan's monthly limit of the test settings (5), answers 200 every time, where a Free key's next call answers 429;
  - the status page's traffic (status.request_figures): its rows are own_requests, outside every API figure;
  - the outside calls and keys of the daily counts (usage_counts.figures, manage.py structure_usage day, and the weekly marketing
    figures, which read the same rows less status.own_key_prefixes()): not among them;
  - the client counts (clients.counter_key, manage.py client_counts day): kind own, by its key and by its User-Agent alone.
The weekly page counts of the patentref repo (ops/pagecounts.py) count its User-Agent as own_requests, apart from visits and
automated requests: that repo's tests/test_wave16_am_release.py.
"""
import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone

from django.conf import settings
from django.http import HttpResponse
from django.test import Client, RequestFactory

from API.models import APIUserKey
from lapse_accounts import clients, metering, requestlog, status, usage_counts
from lapse_accounts.models import AccountKey

UA = "patentref-keyed-check/1.0 (the server's own check; https://patentref.io/api/v1/meta/status/)"   # keyed_check.py's UA
QUERY = {"q": json.dumps({"patent_id": "10000000"}, separators=(",", ":")), "f": json.dumps(["patent_id"], separators=(",", ":"))}


def _operator_key():
    """a key as lapse_tools/create_test_key.py mints the operator's: no account (another name than its lapse-local-test, which
    settings.LAPSE_OWN_KEY_NAMES lists, so the other tests' own-key sets stay as they are)"""
    rec, key = APIUserKey.objects.create_key(name="am-keyed-check-test", username="am-keyed-check", email="am-keyed-check@localhost")
    metering.forget_prefix(rec.prefix)
    return rec, key


def test_the_keyed_query_spends_no_monthly_cap(monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_FREE_MONTHLY_LIMIT", 5)
    rec, key = _operator_key()
    info = metering.subject_for_prefix(rec.prefix)
    assert info["account"] is False and info["plan"] is None and info["monthly_limit"] is None
    assert metering.plan_limits(None) == (None, 45)
    c = Client()
    codes = [c.get("/api/v1/patent/", QUERY, HTTP_X_API_KEY=key, HTTP_USER_AGENT=UA).status_code for _ in range(8)]
    assert codes == [200] * 8, codes                     # past the Free plan's 5: no monthly cap
    assert metering.usage_summary(prefix=rec.prefix)["monthly_limit"] is None
    frec, fkey = APIUserKey.objects.create_key(name="free", username="free@example.test", email="free@example.test")
    AccountKey.objects.create(api_key=frec, supabase_user_id=str(uuid.uuid4()), email="free@example.test")
    metering.forget_prefix(frec.prefix)
    fcodes = [c.get("/api/v1/patent/", QUERY, HTTP_X_API_KEY=fkey, HTTP_USER_AGENT="curl/8.5.0").status_code for _ in range(6)]
    assert fcodes == [200] * 5 + [429], fcodes           # the cap the operator key does not have
    for r in (rec, frec):                                # the test DB is shared by the session: take both keys out again
        AccountKey.objects.filter(api_key=r).delete()
        metering.forget_prefix(r.prefix)
        r.delete()


def test_no_figure_counts_the_keyed_checks_calls(tmp_path, monkeypatch):
    op = ".".join(("opkey001", "s" * 24))                 # made up: prefix, dot, rest
    kf = tmp_path / "test_api_key.txt"
    kf.write_text(op + "\n", encoding="utf-8")
    monkeypatch.setenv("LAPSE_API_KEY_FILE", str(kf))
    monkeypatch.setattr(settings, "LAPSE_OWN_KEY_FILES", None, raising=False)
    monkeypatch.setattr(status, "_own_cache", {"at": 0.0, "prefixes": frozenset()})
    assert "opkey001" in status.own_key_prefixes()        # the operator key's prefix, read from its file
    monkeypatch.setattr(settings, "LAPSE_CLIENT_COUNTS", True)
    path = str(tmp_path / "usage.sqlite3")
    monkeypatch.setattr(settings, "USAGE_LOG_SQLITE_PATH", path)
    monkeypatch.setattr(settings, "USAGE_LOG_BACKEND", "sqlite")
    monkeypatch.setattr(requestlog, "writer", requestlog._Writer())
    mw = requestlog.RequestLogMiddleware(lambda req: HttpResponse("x"))
    mw.on = True
    rf = RequestFactory()
    outside = ".".join(("userkey1", "u" * 24))
    t0 = time.time()
    for _ in range(3):                                    # three runs of the keyed check
        mw(rf.get("/api/v1/patent/", QUERY, HTTP_X_API_KEY=op, HTTP_USER_AGENT=UA))
    for _ in range(2):                                    # two calls of an outside client
        mw(rf.get("/api/v1/patent/", QUERY, HTTP_X_API_KEY=outside, HTTP_USER_AGENT="curl/8.5.0"))
    requestlog.writer.flush()
    con = sqlite3.connect(path)
    assert con.execute("SELECT COUNT(*) FROM request_log").fetchone()[0] == 5   # every response has its row
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rows = con.execute("SELECT area, kind, n FROM client_counts WHERE day = ? ORDER BY kind", (day,)).fetchall()
    con.close()
    f = status.request_figures(path, t0 - 60)
    assert f["requests"] == 2 and f["ok"] == 2 and f["own_requests"] == 3            # the status page's traffic
    u = usage_counts.figures(path, t0 - 60, t0 + 60)
    assert u["outside_calls"] == 2 and u["outside_keys"] == 1                         # the outside calls and keys
    assert rows == [("data", "own", 3), ("data", "tool/curl", 2)]                      # the client counts
    assert clients.counter_key(t0, "/api/v1/patent/", UA, False)[2] == "own"          # by its User-Agent alone too
