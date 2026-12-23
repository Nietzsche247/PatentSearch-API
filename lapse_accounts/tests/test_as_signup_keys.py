"""Release AS (PatentRef 1.33.0): the key and sign-up limits after the key farm of December 2026 (lapse_accounts/signup_limits.py,
lapse_accounts/views.py KeysView.post, lapse_accounts/throttling.py AddressDayThrottle). Supabase Auth's answers come from the
conftest's supabase_auth fixture (no network).

  python -m pytest lapse_accounts/tests/test_as_signup_keys.py -q -p no:django
"""
import json
import re
import uuid

import pytest
from django.conf import settings

from API.models import APIUserKey
from lapse_accounts import abuse, metering, signup_limits, throttling
from lapse_accounts.models import AccountKey, WindowCount

KEYS = "/api/v1/meta/keys/"
DETAIL = "/api/v1/patent/10000000/"
BARRED = re.compile(r"\b(risk\w*|clear\w*|safe\w*|free to use|invalid\w*|valid\w*|scope\w*|breadth\w*|strength\w*|broad\w*|"
                    r"narrow\w*|infring\w*|no other|first)\b", re.I)
REASONS = []


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    abuse.reset_caches()
    WindowCount.objects.all().delete()
    monkeypatch.setattr(settings, "LAPSE_FREE_MONTHLY_LIMIT", 100000)
    monkeypatch.setattr(settings, "LAPSE_FREE_MINUTE_LIMIT", 1000)
    monkeypatch.setattr(throttling, "timer", lambda: 1_900_000_000.0 + 5)
    monkeypatch.setattr(abuse, "timer", lambda: 1_900_000_000.0 + 5)
    yield
    abuse.reset_caches()


def post(client, token, addr="127.0.0.1", **body):
    body.setdefault("terms_version", settings.LAPSE_TERMS_VERSION)
    r = client.post(KEYS, data=json.dumps(body), content_type="application/json", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR=addr)
    if r.has_header("X-Status-Reason"):
        REASONS.append(r["X-Status-Reason"])
    return r


def new_token(token_factory, email=None):
    sub = str(uuid.uuid4())
    return token_factory(sub=sub, email=email or f"u-{sub[:8]}@d{sub[:8]}.example.test"), sub


def refused(r, http_status, code, words):
    assert r.status_code == http_status, (r.status_code, r.content)
    assert r["X-Status-Reason-Code"] == code and words in r["X-Status-Reason"], r["X-Status-Reason"]


# ---- 1. an account whose key the operator revoked
def test_an_account_the_operator_revoked_gets_no_new_key(client, token_factory, supabase_auth):
    token, sub = new_token(token_factory)
    assert post(client, token).status_code == 201
    acct = AccountKey.objects.get(supabase_user_id=sub)
    acct.api_key.revoke()   # as the kg2 kit does it: APIUserKey.revoke() and metering.forget_prefix
    metering.forget_prefix(acct.prefix)
    calls = len(supabase_auth["calls"])
    for action in ("create", "rotate"):
        refused(post(client, token, action=action), 403, "ERR_KEY", "PatentRef revoked this account's key")
    assert AccountKey.objects.filter(supabase_user_id=sub).count() == 1 and len(supabase_auth["calls"]) == calls   # nothing asked of Supabase
    assert signup_limits.operator_revoked(sub) and not signup_limits.operator_revoked(str(uuid.uuid4()))
    # the keys list still answers, with the revoked key
    keys = client.get(KEYS, HTTP_AUTHORIZATION="Bearer " + token).json()["keys"]
    assert len(keys) == 1 and keys[0]["revoked"] is True


def test_a_rotation_is_not_a_revocation(client, token_factory):
    token, sub = new_token(token_factory)
    assert post(client, token).status_code == 201
    r = post(client, token, action="rotate")
    assert r.status_code == 201 and r.json()["rotated_from"]
    assert not signup_limits.operator_revoked(sub)
    assert post(client, token).status_code == 200 and AccountKey.objects.filter(supabase_user_id=sub).count() == 2


# ---- 2. a confirmed email address before a new account's key
def test_a_new_accounts_key_needs_its_email_confirmed(client, token_factory, supabase_auth):
    supabase_auth["user"] = lambda c: (200, {"id": c["sub"], "email": c["email"], "email_confirmed_at": None})
    token, sub = new_token(token_factory)
    refused(post(client, token), 403, "ERR_AUTH", "Confirm the email address with the link in the sign-up mail")
    assert not AccountKey.objects.filter(supabase_user_id=sub).exists()
    assert supabase_auth["calls"] == ["/auth/v1/settings", "/auth/v1/user"]
    supabase_auth["user"] = lambda c: (200, {"id": c["sub"], "email": c["email"].upper(), "email_confirmed_at": "2026-12-23T10:00:00Z"})
    assert post(client, token).status_code == 201   # once confirmed (the email compared without case)


def test_the_sign_in_service_not_answering_mints_nothing(client, token_factory, supabase_auth):
    token, sub = new_token(token_factory)
    supabase_auth["user"] = OSError("no route")
    r = post(client, token)
    refused(r, 503, "ERR_AUTH", "did not answer")
    assert r["Retry-After"] == "60"
    supabase_auth["user"] = lambda c: (500, None)
    refused(post(client, token), 503, "ERR_AUTH", "did not answer")
    supabase_auth["user"] = lambda c: (401, {"msg": "bad jwt"})
    refused(post(client, token), 401, "ERR_AUTH", "did not accept the token")
    supabase_auth["user"] = lambda c: (200, {"id": str(uuid.uuid4()), "email": c["email"], "email_confirmed_at": "2026-12-01T00:00:00Z"})
    refused(post(client, token), 401, "ERR_AUTH", "names another account")
    supabase_auth["user"] = lambda c: (200, {"id": c["sub"], "email": "other@example.test", "email_confirmed_at": "2026-12-01T00:00:00Z"})
    refused(post(client, token), 401, "ERR_AUTH", "names another account")
    assert not AccountKey.objects.filter(supabase_user_id=sub).exists()


def test_a_project_that_confirms_nobody_by_mail_mints_no_new_account_key(client, token_factory, supabase_auth):
    old, _ = new_token(token_factory)
    assert post(client, old).status_code == 201
    signup_limits.reset_caches()
    supabase_auth["settings"] = {"mailer_autoconfirm": True}
    token, sub = new_token(token_factory)
    r = post(client, token)
    refused(r, 503, "ERR_AUTH", "confirm its email address")
    assert r["Retry-After"] == "3600" and not AccountKey.objects.filter(supabase_user_id=sub).exists()
    # an account that has its key keeps it, and rotates it, with no call to Supabase
    calls = len(supabase_auth["calls"])
    assert post(client, old).status_code == 200 and post(client, old, action="rotate").status_code == 201
    assert len(supabase_auth["calls"]) == calls


def test_the_settings_are_read_once_in_ten_minutes_and_kept_for_a_day(supabase_auth):
    now = 2_000_000_000.0
    assert signup_limits.auth_settings(now)["mailer_autoconfirm"] is False
    assert signup_limits.auth_settings(now + 300)["mailer_autoconfirm"] is False
    assert supabase_auth["calls"] == ["/auth/v1/settings"]
    supabase_auth["settings"] = OSError("down")
    assert signup_limits.auth_settings(now + 700)["mailer_autoconfirm"] is False            # the last good answer stands
    assert signup_limits.auth_settings(now + 700 + signup_limits.SETTINGS_KEEP) is None     # a day later: none known
    assert len(supabase_auth["calls"]) == 3


def test_settings_unknown_leave_the_record_to_decide(client, token_factory, supabase_auth):
    supabase_auth["settings"] = OSError("down")
    token, sub = new_token(token_factory)
    assert post(client, token).status_code == 201
    supabase_auth["user"] = lambda c: (200, {"id": c["sub"], "email": c["email"], "email_confirmed_at": ""})
    t2, _ = new_token(token_factory)
    refused(post(client, t2), 403, "ERR_AUTH", "Confirm the email address")


def test_the_check_can_be_turned_off(client, token_factory, supabase_auth, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_REQUIRE_CONFIRMED_EMAIL", "0")
    supabase_auth["user"] = OSError("down")
    token, _ = new_token(token_factory)
    assert post(client, token).status_code == 201 and supabase_auth["calls"] == []


# ---- 3. one key per account: minted or rotated keys a day
def test_keys_minted_or_rotated_per_account_a_day(client, token_factory, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_KEY_MINTS_PER_ACCOUNT_DAILY", 3)
    token, sub = new_token(token_factory)
    codes = [post(client, token).status_code] + [post(client, token, action="rotate").status_code for _ in range(3)]
    assert codes == [201, 201, 201, 429]
    active = AccountKey.objects.filter(supabase_user_id=sub, api_key__revoked=False)
    assert active.count() == 1   # the refused rotation left the active key alone
    r = post(client, token, action="rotate")
    refused(r, 429, "ERR_SIGNUP_LIMIT", "minted or rotated 3 keys today")
    assert 1 <= int(r["Retry-After"]) <= 86401
    assert post(client, token).status_code == 200   # a create while a key is active answers that key: never a second key


# ---- 4. a new account: throwaway domains, per domain and per address
def test_throwaway_domains_from_the_maintained_list(client, token_factory):
    from_file = sorted(signup_limits._read_list(signup_limits.LIST_FILE) - signup_limits.BUILT_IN_DISPOSABLE)[0]
    for email in ("a@euploading.com", "b@x.euploading.com", f"c@{from_file}", "d@MAILINATOR.com"):
        token, sub = new_token(token_factory, email)
        refused(post(client, token), 403, "ERR_AUTH", "disposable email domains are not accepted")
        assert not AccountKey.objects.filter(supabase_user_id=sub).exists()
    for email in ("e@proton.me", "f@tuta.com", "g@gmx.de", "h@protonmail.com", "i@mail.example.org"):
        token, _ = new_token(token_factory, email)
        assert post(client, token).status_code == 201, email


def test_the_boxs_own_list_is_read_again_when_it_changes(client, token_factory, tmp_path, monkeypatch):
    extra = tmp_path / "extra.txt"
    extra.write_text("# the box's own list\nfarm-one.example\n", encoding="utf-8")
    monkeypatch.setattr(settings, "LAPSE_DISPOSABLE_DOMAINS_FILE", str(extra))
    signup_limits.reset_caches()
    assert signup_limits.is_disposable("farm-one.example") and not signup_limits.is_disposable("farm-two.example")
    extra.write_text("farm-one.example\nFarm-Two.Example\nproton.me\n", encoding="utf-8")
    assert signup_limits.is_disposable("mx.farm-two.example") and not signup_limits.is_disposable("proton.me")
    token, _ = new_token(token_factory, "x@farm-two.example")
    refused(post(client, token), 403, "ERR_AUTH", "(farm-two.example)")


def test_the_list_file(tmp_path):
    text = signup_limits.LIST_FILE.read_text(encoding="utf-8")
    head = [ln for ln in text.splitlines() if ln.startswith("#")]
    doms = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert "CC0 1.0" in "\n".join(head) and re.search(r"commit [0-9a-f]{40}", "\n".join(head))
    assert doms == sorted(set(doms)) and all(d == d.lower() and "." in d and " " not in d for d in doms) and len(doms) > 10000
    assert not set(doms) & signup_limits.PRIVATE_MAIL_ALLOWED and not set(doms) & signup_limits.PUBLIC_MAIL_DOMAINS
    assert "euploading.com" in doms and all(ord(c) < 127 for c in text)


def test_new_accounts_per_client_address_a_day(client, token_factory, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_ADDRESS_DAILY", 2)
    toks = [new_token(token_factory) for _ in range(3)]
    codes = [post(client, t, addr="203.0.113.7").status_code for t, _ in toks]
    assert codes == [201, 201, 429]
    r = post(client, toks[2][0], addr="203.0.113.7")
    refused(r, 429, "ERR_SIGNUP_LIMIT", "this network address: 2 new accounts a day")
    # the refused tries gave back what the domain counters took before the address counter refused
    assert WindowCount.objects.get(subject="addr:203.0.113.7").count == 2
    third = "d" + toks[2][1][:8] + ".example.test"
    assert sum(w.count for w in WindowCount.objects.filter(subject__in=["domain:" + third, "domain30:" + third])) == 0
    assert post(client, toks[2][0], addr="203.0.113.8").status_code == 201   # another address has its own allowance
    for _ in range(4):   # the box itself and the docker networks are not counted per address
        assert post(client, new_token(token_factory)[0], addr="127.0.0.1").status_code == 201


def test_new_accounts_per_domain_in_30_days_but_not_on_a_public_mail_service(client, token_factory, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_DOMAIN_30D", 2)
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_DOMAIN_DAILY", 10)
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY", 4)
    codes = [post(client, new_token(token_factory, f"p{i}@corp.example")[0]).status_code for i in range(3)]
    assert codes == [201, 201, 429]
    refused(post(client, new_token(token_factory, "p9@corp.example")[0]), 429, "ERR_SIGNUP_LIMIT",
            "the domain corp.example: 2 new accounts in 30 days")
    codes = [post(client, new_token(token_factory, f"g{i}@gmail.com")[0]).status_code for i in range(5)]
    assert codes == [201, 201, 201, 201, 429]   # gmail.com: the public day's number, no 30-day cap
    assert not WindowCount.objects.filter(subject="domain30:gmail.com").exists()


def test_existing_accounts_are_never_counted_as_new(client, token_factory, monkeypatch, supabase_auth):
    token, _ = new_token(token_factory)
    assert post(client, token, addr="198.51.100.20").status_code == 201
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_ADDRESS_DAILY", 0)   # no new account from anywhere now
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_DOMAIN_DAILY", 0)
    calls = len(supabase_auth["calls"])
    assert post(client, token, addr="198.51.100.20").status_code == 200
    assert post(client, token, addr="198.51.100.20", action="rotate").status_code == 201
    assert len(supabase_auth["calls"]) == calls


# ---- 5. the key-burst counters the watchdog reads
def test_every_key_asked_for_counts_toward_the_burst_counters(client, token_factory, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_SIGNUP_ADDRESS_DAILY", 1)
    for i in range(3):
        post(client, new_token(token_factory, f"k{i}@burst.example")[0], addr="192.0.2.50")
    post(client, new_token(token_factory, "k9@gmail.com")[0], addr="127.0.0.1")
    rows = {w.subject: (w.win.split(":")[0], w.count) for w in WindowCount.objects.filter(win__startswith="keyburst:")}
    assert rows["burst:d:burst.example"] == ("keyburst", 3) and rows["burst:a:192.0.2.50"] == ("keyburst", 3)   # 1 minted, 2 refused
    assert rows["burst:p:gmail.com"] == ("keyburst", 1) and not any(s.startswith("burst:a:127.") for s in rows)
    assert AccountKey.objects.filter(email__endswith="@burst.example").count() == 1


# ---- the per-address cap on keyed requests across keys
def account_key(email):
    rec, key = APIUserKey.objects.create_key(name="as", username=email, email=email)
    AccountKey.objects.create(api_key=rec, supabase_user_id=str(uuid.uuid4()), email=email)
    metering.forget_prefix(rec.prefix)
    return key


def test_keyed_requests_per_address_a_day_across_keys(client, monkeypatch):
    monkeypatch.setattr(settings, "LAPSE_IP_PER_DAY", 3)
    k1, k2 = account_key("a@as.example"), account_key("b@as.example")
    codes = [client.get(DETAIL, HTTP_X_API_KEY=k, REMOTE_ADDR="198.51.100.4").status_code for k in (k1, k2, k1, k2)]
    assert codes == [200, 200, 200, 429]
    r = client.get(DETAIL, HTTP_X_API_KEY=k1, REMOTE_ADDR="198.51.100.4")
    assert r.status_code == 429 and 1 <= int(r["Retry-After"]) <= 86401
    assert r.json() == {"detail": f"Request was throttled. Expected available in {int(r['Retry-After'])} seconds."}
    assert client.get(DETAIL, HTTP_X_API_KEY=k1, REMOTE_ADDR="198.51.100.5").status_code == 200   # another address
    # the throttled requests did not spend the month
    assert metering.usage_summary(prefix=k1.split(".", 1)[0])["count"] == 3


def test_what_the_daily_cap_leaves_out(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "LAPSE_IP_PER_DAY", 1)
    k = account_key("c@as.example")
    # the box itself and the docker networks
    assert [client.get(DETAIL, HTTP_X_API_KEY=k, REMOTE_ADDR="127.0.0.1").status_code for _ in range(3)] == [200] * 3
    # an AI platform's network from the hosted MCP config, and LAPSE_SHARED_ADDRESSES
    conf = tmp_path / "hosted.json"
    conf.write_text(json.dumps({"platforms": {"claude": ["160.79.104.0/21"], "chatgpt": ["100.31.168.162/32"]}}), encoding="utf-8")
    monkeypatch.setattr(settings, "LAPSE_MCP_HOSTED_CONFIG", str(conf))
    monkeypatch.setattr(settings, "LAPSE_SHARED_ADDRESSES", "203.0.113.128/25")
    signup_limits.reset_caches()
    for addr in ("160.79.105.9", "100.31.168.162", "203.0.113.200"):
        assert [client.get(DETAIL, HTTP_X_API_KEY=k, REMOTE_ADDR=addr).status_code for _ in range(2)] == [200, 200], addr
    assert [client.get(DETAIL, HTTP_X_API_KEY=k, REMOTE_ADDR="203.0.113.5").status_code for _ in range(2)] == [200, 429]
    # a key without an account (the operator's own) is not counted
    rec, op = APIUserKey.objects.create_key(name="lapse-local-test", username="op", email=None)
    assert [client.get(DETAIL, HTTP_X_API_KEY=op, REMOTE_ADDR="203.0.113.6").status_code for _ in range(3)] == [200] * 3
    # nor the key of a plan other than Free (none is sold yet): the cap is the Free keys' (the docs: "across all its Free keys")
    t = throttling.AddressDayThrottle()
    req = type("R", (), {"META": {"HTTP_X_API_KEY": k}, "_request": type("H", (), {})()})()
    monkeypatch.setattr(throttling, "_key_subject", lambda request: ("user:9", True, "team"))
    assert t.subject(req) is None
    monkeypatch.setattr(throttling, "_key_subject", lambda request: ("user:9", True, "free"))
    monkeypatch.setattr(t, "get_ident", lambda request: "203.0.113.7")
    assert t.subject(req) == "ip:203.0.113.7"


def test_the_daily_cap_is_the_free_month_unless_set(monkeypatch):
    t = throttling.AddressDayThrottle()
    monkeypatch.setattr(settings, "LAPSE_IP_PER_DAY", 0)
    monkeypatch.setattr(settings, "LAPSE_FREE_MONTHLY_LIMIT", 1000)
    assert t.limits(None, "ip:x") == (1000, 86400)
    monkeypatch.setattr(settings, "LAPSE_IP_PER_DAY", 2500)
    assert t.limits(None, "ip:x") == (2500, 86400)
    assert "lapse_accounts.throttling.AddressDayThrottle" in settings.REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"]


def test_shared_addresses(tmp_path, monkeypatch):
    conf = tmp_path / "hosted.json"
    conf.write_text(json.dumps({"platforms": {"claude": ["160.79.104.0/21", "2607:6bc0::/48"], "chatgpt": []}}), encoding="utf-8")
    monkeypatch.setattr(settings, "LAPSE_MCP_HOSTED_CONFIG", str(conf))
    signup_limits.reset_caches()
    assert signup_limits.shared_address("160.79.111.255") and not signup_limits.shared_address("160.79.112.0")
    assert signup_limits.shared_address("2607:6bc0::1") and not signup_limits.shared_address("2607:6bc1::1")
    assert signup_limits.shared_address("127.0.0.1") and signup_limits.shared_address("172.18.0.2") and signup_limits.shared_address("unknown")
    conf.write_text(json.dumps({"platforms": {"chatgpt": ["198.51.100.0/24"]}}), encoding="utf-8")
    assert signup_limits.shared_address("198.51.100.9") and not signup_limits.shared_address("160.79.104.1")
    conf.write_text("not json", encoding="utf-8")
    assert not signup_limits.shared_address("198.51.100.9")   # a config that does not read leaves the platforms out


# ---- the watchdog's key_burst alert stays the operator's
def test_a_key_burst_alert_never_puts_the_status_at_degraded(monkeypatch):
    import collections

    from lapse_accounts import status

    stubs = {"db_check": lambda: (True, "20261215.2", "ok"), "uptime_figures": lambda *a: {}, "external_check_figures": lambda *a: {},
             "keyed_check_figures": lambda *a: {}, "official_uptime": lambda *a: None, "request_figures": lambda *a: {},
             "figures_30d": lambda *a: {}, "refresh_figures": lambda *a: {}, "box_figures": lambda *a: {}, "code_version": lambda: "x",
             "paths": lambda: collections.defaultdict(str)}
    for name, fn in stubs.items():
        monkeypatch.setattr(status, name, fn)
    burst = {"time": "2026-12-24T00:00:00Z", "check": "key_burst", "state": "breach", "detail": "domain farm.example 9"}
    monkeypatch.setattr(status, "alert_figures", lambda p: {"open": [burst], "recent": [burst]})
    assert status.collect()["state"] == ("ok", "All checks passing.")
    other = {"time": "2026-12-24T00:01:00Z", "check": "memory", "state": "breach"}
    monkeypatch.setattr(status, "alert_figures", lambda p: {"open": [burst, other], "recent": [other, burst]})
    assert status.collect()["state"] == ("degraded", status.ALERTS_SENTENCE.format(n=1))


def test_the_public_figures_leave_the_key_burst_check_out():
    from lapse_accounts import status

    data = {"uptime": {}, "alerts": {"open": [{"time": "t", "check": "key_burst", "state": "breach", "detail": "domain farm.example 9"}],
                                     "recent": [{"time": "t", "check": "key_burst", "state": "breach"},
                                                {"time": "t2", "check": "memory", "state": "recovered"}]},
            "box": {"disks": [], "memory": None, "backup": None,
                    "watchdog": {"t": "t", "checks": {"key_burst": {"ok": False, "detail": "domain farm.example 9"}, "memory": {"ok": True}}}}}
    d = status.public_view(data)
    assert d["alerts"]["open"] == [] and [a["check"] for a in d["alerts"]["recent"]] == ["memory"]
    assert sorted(d["box"]["watchdog"]["checks"]) == ["memory"] and "farm.example" not in json.dumps(d)


def test_the_reasons_are_plain_words():
    """Every reason the release writes (the sign-up page shows it to the person), read from the module's own calls, and the ones
    the tests above saw."""
    import ast

    src = open(signup_limits.__file__, encoding="utf-8").read()
    texts = []

    def text_of(arg):
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return arg.value
        if isinstance(arg, ast.JoinedStr):
            return "".join(p.value for p in arg.values if isinstance(p, ast.Constant) and isinstance(p.value, str))
        return None

    for node in ast.walk(ast.parse(src)):
        args = []
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") in ("_error", "_limit_response"):
            args = node.args
        elif isinstance(node, ast.Tuple):   # the reasons of the sign-up caps sit in new_account_check's plan
            args = node.elts
        texts += [t for t in map(text_of, args) if t and " " in t]
    assert len(texts) >= 10 and any("new accounts in 30 days" in t for t in texts)
    for text in texts + REASONS:
        assert not BARRED.search(text) and all(ord(c) < 127 for c in text), text
