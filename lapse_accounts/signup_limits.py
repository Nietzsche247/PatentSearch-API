"""Key and sign-up limits (release AS, PatentRef 1.33.0), grown from gate 5.6's per-domain sign-up cap after the key farm of
December 2026: one operator minted 86 Free keys on one email domain from 4 cloud addresses (Dec 10 to 21) and spread its calls
over them to get around the monthly allowance and the per-minute rate (bus rows 867, 905, 922, 948 and 961; the coordinator's
check of 2026-12-22, C:\\anitw\\m6_w51\\keygroup_check_1222.md).

What POST /api/v1/meta/keys/ checks before it mints a key (lapse_accounts/views.py KeysView.post calls these, in this order):

1. operator_revoked(user_id): an account that holds key rows and no active key had its keys revoked by the operator (a rotation
   always leaves the account one active key, the new one; nothing else revokes an account key). Such an account gets no new key:
   403 ERR_KEY. Before release AS the sign-up checks ran only for an account with no key row at all, so an account the operator
   revoked minted a new key at once.
2. email_confirmed(token, claims), for a new account's key only: the caller's own record from Supabase Auth (GET
   <SUPABASE_URL>/auth/v1/user with the caller's token and the public anon key, as the browser's own client reads it) must name the
   token's user and email and carry email_confirmed_at; and the project's public auth settings (GET /auth/v1/settings) must not
   confirm addresses by themselves (mailer_autoconfirm), since Supabase then sets email_confirmed_at at sign-up. The settings are
   read at most every SETTINGS_TTL seconds; when they cannot be read the last answer read stands for a day, and after that the
   record alone decides. No answer from Supabase for the record: 503 ERR_AUTH with Retry-After 60 (the new account waits; keys in
   use are untouched). LAPSE_REQUIRE_CONFIRMED_EMAIL=0 turns the check off.
3. mint_allowance(user_id): at most LAPSE_KEY_MINTS_PER_ACCOUNT_DAILY keys minted or rotated per account per UTC day (429
   ERR_SIGNUP_LIMIT). The account stays one key: a create while a key is active answers that key, a rotation revokes it.
4. new_account_check(email, address), for a new account's key only: a throwaway email domain is refused (403 ERR_AUTH; the
   maintained list lapse_accounts/disposable_domains.txt, the short built-in list BUILT_IN_DISPOSABLE and the box's own list
   LAPSE_DISPOSABLE_DOMAINS_FILE, one domain a line, read again when it changes; the domains of PRIVATE_MAIL_ALLOWED are never
   refused); then new accounts per email domain per UTC day (LAPSE_SIGNUP_DOMAIN_DAILY; a public mail domain such as gmail.com,
   LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY), per email domain per 30 days for a domain that is not a public mail domain
   (LAPSE_SIGNUP_DOMAIN_30D), and per client address per UTC day (LAPSE_SIGNUP_ADDRESS_DAILY): 429 ERR_SIGNUP_LIMIT with
   Retry-After to the end of the window. A refusal gives back what the counters before it took. The box itself and the docker
   networks (LAPSE_TRUSTED_PROXIES) and the shared addresses of AI platforms are not counted per address (shared_address).
5. count_attempt(email, address): every key the request would mint (allowed or refused by 4) adds one to the key-burst counters,
   per email domain and per client address per UTC day, with no limit (WindowCount rows, scope keyburst: burst:d:<domain>,
   burst:p:<public mail domain>, burst:a:<address>). The box's watchdog reads them (patentref ops/systemd/watchdog.py, check
   key_burst) and files a desk item when one reaches its threshold.

The per-address daily cap on keyed data requests across keys is lapse_accounts/throttling.py AddressDayThrottle; it skips the
same shared addresses (shared_address).
"""
import ipaddress
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from django.conf import settings
from rest_framework import status
from rest_framework.response import Response

from lapse_accounts import ratelimit

log = logging.getLogger("lapse_accounts")

SCOPE_SIGNUP = "signup"           # domain:<domain>, a UTC day (gate 5.6's counter, unchanged)
SCOPE_SIGNUP_30D = "signup30"     # domain:<domain>, 30 days, a domain that is not a public mail domain
SCOPE_SIGNUP_ADDR = "signupaddr"  # addr:<address>, a UTC day
SCOPE_MINT = "mint"               # user:<supabase user id>, a UTC day: keys minted or rotated
SCOPE_BURST = "keyburst"          # burst:d:<domain>, burst:p:<public mail domain>, burst:a:<address>, a UTC day, no limit
DAY = 86400
DAYS_30 = 30 * DAY
SETTINGS_TTL = 600
SETTINGS_KEEP = DAY
HTTP_TIMEOUT = 5
LIST_FILE = Path(__file__).resolve().parent / "disposable_domains.txt"

# The short list gate 5.6 shipped (lapse_accounts/views.py until release AS), kept so a list file that cannot be read never
# leaves the best-known throwaway domains open.
BUILT_IN_DISPOSABLE = frozenset("""
10minutemail.com 10minutemail.net 20minutemail.com 33mail.com anonbox.net binkmail.com bobmail.info burnermail.io
byom.de courriel.fr.nf deadaddress.com discard.email dispostable.com dropmail.me emailondeck.com emailtemporanea.com
fakeinbox.com fakemail.net filzmail.com getairmail.com getnada.com guerrillamail.biz guerrillamail.com guerrillamail.de
guerrillamail.info guerrillamail.net guerrillamail.org guerrillamailblock.com grr.la harakirimail.com inboxkitten.com
jetable.org koszmail.pl kurzepost.de lroid.com mail-temp.com mail.tm mailcatch.com maildrop.cc mailexpire.com
mailinator.com mailinator.net mailinator2.com mailnesia.com mailnull.com mailsac.com mailtemp.info meltmail.com
mintemail.com mohmal.com moakt.com mytemp.email nada.email nowmymail.com objectmail.com owlpic.com pokemail.net
proxymail.eu rcpt.at sharklasers.com spam4.me spamgourmet.com spambox.us spamfree24.org spamherelots.com
temp-mail.io temp-mail.org tempail.com tempemail.co tempemail.com tempinbox.com tempmail.com tempmail.de tempmail.net
tempmailo.com tempmailaddress.com tempr.email temporaryemail.net throwawaymail.com throwam.com tmail.ws
tmpmail.net tmpmail.org trash-mail.com trashmail.com trashmail.de trashmail.me trashmail.net yopmail.com yopmail.fr
yopmail.net zetmail.com euploading.com
""".split())

# Private mail services that people choose on purpose: never on the throwaway list, whatever a list file says (bus row 905).
PRIVATE_MAIL_ALLOWED = frozenset("""
proton.me protonmail.com protonmail.ch pm.me tuta.com tuta.io tutanota.com tutanota.de tutamail.com tutao.de keemail.me
gmx.com gmx.net gmx.de gmx.at gmx.ch gmx.us gmx.co.uk gmx.fr gmx.es web.de mail.com posteo.de posteo.net mailbox.org
fastmail.com fastmail.fm hey.com startmail.com runbox.com mailfence.com disroot.org riseup.net
""".split())

# Large public mail services: many unrelated people share one of these domains, so a new-account cap per domain would stop
# honest people; they get LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY a day and no 30-day cap (the per-address cap still applies).
PUBLIC_MAIL_DOMAINS = frozenset("""
gmail.com googlemail.com outlook.com hotmail.com hotmail.co.uk hotmail.fr hotmail.de hotmail.it live.com live.co.uk msn.com
yahoo.com yahoo.co.uk yahoo.co.jp yahoo.fr yahoo.de ymail.com rocketmail.com icloud.com me.com mac.com aol.com
qq.com 163.com 126.com yeah.net sina.com foxmail.com naver.com daum.net hanmail.net yandex.ru yandex.com ya.ru mail.ru
inbox.ru list.ru bk.ru rambler.ru libero.it virgilio.it orange.fr free.fr laposte.net sfr.fr t-online.de freenet.de
seznam.cz wp.pl o2.pl interia.pl onet.pl zoho.com zohomail.com rediffmail.com comcast.net verizon.net att.net sbcglobal.net
bellsouth.net cox.net charter.net earthlink.net shaw.ca rogers.com sympatico.ca bigpond.com optusnet.com.au btinternet.com
sky.com virginmedia.com ntlworld.com uol.com.br bol.com.br terra.com.br
""".split()) | PRIVATE_MAIL_ALLOWED

_lock = threading.Lock()
_lists = {"sig": None, "domains": frozenset()}
_networks = {"sig": None, "v4": {}, "v6": {}}
_auth_settings = {"at": 0.0, "ok_at": 0.0, "value": None}


def setting(name, default):
    return getattr(settings, name, default)


def _error(code, reason, http_status, retry_after=None):
    resp = Response(status=http_status, data={"error": True}, headers={"X-Status-Reason": reason, "X-Status-Reason-Code": code})
    if retry_after is not None:
        resp["Retry-After"] = str(max(1, int(retry_after)))
    return resp


def _limit_response(wait, reason):
    from lapse_accounts import abuse

    resp = abuse.throttled_response(wait)
    resp["X-Status-Reason"] = reason
    resp["X-Status-Reason-Code"] = "ERR_SIGNUP_LIMIT"
    return resp


# ---- email domains
def email_domain(email):
    return (email or "").rsplit("@", 1)[-1].strip().lower().rstrip(".")


def _read_list(path):
    out = set()
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.split("#", 1)[0].strip().lower().rstrip(".")
            if line and "." in line and " " not in line:
                out.add(line)
    return out


def _sig(path):
    try:
        st = os.stat(path)
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), None, None)


def disposable_domains():
    """Every throwaway domain in force: the built-in list, the maintained list file beside this module and the box's own list
    (LAPSE_DISPOSABLE_DOMAINS_FILE), less the private mail services of PRIVATE_MAIL_ALLOWED. Read again when a file changes."""
    extra = str(setting("LAPSE_DISPOSABLE_DOMAINS_FILE", "") or "")
    sig = (_sig(LIST_FILE), _sig(extra) if extra else None)
    with _lock:
        if _lists["sig"] == sig:
            return _lists["domains"]
    found = set(BUILT_IN_DISPOSABLE)
    for path in (LIST_FILE, extra):
        if not path:
            continue
        try:
            found |= _read_list(path)
        except OSError:
            if path == LIST_FILE:
                log.warning("the throwaway domain list %s could not be read; the built-in list stands", path)
    domains = frozenset(found - PRIVATE_MAIL_ALLOWED)
    with _lock:
        _lists["sig"], _lists["domains"] = sig, domains
    return domains


def _suffixes(domain):
    parts = domain.split(".")
    return [".".join(parts[i:]) for i in range(len(parts) - 1)]


def is_disposable(domain):
    domain = (domain or "").lower().rstrip(".")
    if not domain or any(s in PRIVATE_MAIL_ALLOWED for s in _suffixes(domain)):
        return False
    known = disposable_domains()
    return any(s in known for s in _suffixes(domain))


def is_public_mail(domain):
    return (domain or "").lower().rstrip(".") in PUBLIC_MAIL_DOMAINS


# ---- shared addresses: the box itself, the docker networks and the AI platforms' published networks
def _platform_networks():
    """The networks of patentref-mcp's hosted config (settings.LAPSE_MCP_HOSTED_CONFIG, platforms.<name>: Claude's and ChatGPT's
    published outbound networks, which carry many people's calls) and LAPSE_SHARED_ADDRESSES (comma separated), grouped by prefix
    length for a quick lookup: {prefixlen: set of network numbers}, one dict for IPv4 and one for IPv6. Read again when the file
    changes; a file that cannot be read leaves only LAPSE_SHARED_ADDRESSES."""
    path = str(setting("LAPSE_MCP_HOSTED_CONFIG", "") or "")
    extra = str(setting("LAPSE_SHARED_ADDRESSES", "") or "")
    sig = (_sig(path) if path else None, extra)
    with _lock:
        if _networks["sig"] == sig:
            return _networks["v4"], _networks["v6"]
    nets = [x.strip() for x in extra.split(",") if x.strip()]
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                plats = (json.load(fh) or {}).get("platforms") or {}
            for vals in plats.values():
                if isinstance(vals, list):
                    nets.extend(str(v) for v in vals)
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    v4, v6 = {}, {}
    for n in nets:
        try:
            net = ipaddress.ip_network(n, strict=False)
        except ValueError:
            continue
        bits = 32 if net.version == 4 else 128
        table = v4 if net.version == 4 else v6
        table.setdefault(net.prefixlen, set()).add(int(net.network_address) >> (bits - net.prefixlen))
    with _lock:
        _networks["sig"], _networks["v4"], _networks["v6"] = sig, v4, v6
    return v4, v6


def shared_address(addr):
    """True for an address many people share or that is the box itself: the box and the docker networks (the trusted proxies of
    lapse_accounts.abuse), an AI platform's published network from the hosted MCP config, or LAPSE_SHARED_ADDRESSES. Such an
    address is not counted per address (new accounts here, keyed requests in throttling.AddressDayThrottle)."""
    from lapse_accounts import abuse

    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return True   # "unknown": nothing to count against
    if abuse._is_trusted(addr):
        return True
    v4, v6 = _platform_networks()
    table, bits = (v4, 32) if ip.version == 4 else (v6, 128)
    n = int(ip)
    return any((n >> (bits - plen)) in nums for plen, nums in table.items())


def reset_caches():
    """Tests: read the lists, the hosted config and the auth settings again."""
    with _lock:
        _lists.update({"sig": None, "domains": frozenset()})
        _networks.update({"sig": None, "v4": {}, "v6": {}})
        _auth_settings.update({"at": 0.0, "ok_at": 0.0, "value": None})


# ---- 1. an account the operator revoked
def operator_revoked(user_id):
    from lapse_accounts.models import AccountKey

    rows = AccountKey.objects.filter(supabase_user_id=user_id)
    return rows.exists() and not rows.filter(api_key__revoked=False).exists()


def revoked_refusal():
    return _error("ERR_KEY", "PatentRef revoked this account's key, so the account gets no new key. To ask about it, write to "
                  "hello@patentref.io from the account's email address.", status.HTTP_403_FORBIDDEN)


# ---- 2. a confirmed email address
def _supabase_get(path, token=None):
    """(HTTP status, JSON body or None) of one GET to the Supabase project with the public anon key (and the caller's own token
    when given). Raises OSError when nothing answers."""
    base = str(setting("SUPABASE_URL", "") or "").rstrip("/")
    if not base:
        raise OSError("SUPABASE_URL is not set")
    headers = {"apikey": str(setting("SUPABASE_ANON_KEY", "") or ""), "Accept": "application/json",
               "User-Agent": "patentref-api (+https://patentref.io)"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:   # noqa: S310 (the project URL from settings)
            raw, code = r.read(1 << 20), r.status
    except urllib.error.HTTPError as e:
        raw, code = e.read(1 << 16), e.code
    try:
        return code, json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return code, None


def auth_settings(now=None):
    """The project's public auth settings (GET /auth/v1/settings), read at most every SETTINGS_TTL seconds; when a read fails the
    last good answer stands for SETTINGS_KEEP seconds; None when none is known."""
    now = time.time() if now is None else now
    with _lock:
        if _auth_settings["value"] is not None and now - _auth_settings["at"] < SETTINGS_TTL:
            return _auth_settings["value"]
        if _auth_settings["value"] is None and now - _auth_settings["at"] < 60:
            return None   # a failed read is not tried again for a minute
        _auth_settings["at"] = now
    try:
        code, body = _supabase_get("/auth/v1/settings")
        if code == 200 and isinstance(body, dict) and "mailer_autoconfirm" in body:
            with _lock:
                _auth_settings["value"], _auth_settings["ok_at"] = body, now
            return body
    except OSError as exc:
        log.warning("Supabase auth settings not read: %s", exc.__class__.__name__)
    with _lock:
        if _auth_settings["value"] is not None and now - _auth_settings["ok_at"] < SETTINGS_KEEP:
            return _auth_settings["value"]
        _auth_settings["value"] = None
    return None


def email_confirmed(token, claims):
    """None when the caller's email address is confirmed, else the answer to send (see the module docstring, item 2)."""
    if str(setting("LAPSE_REQUIRE_CONFIRMED_EMAIL", "1")) in ("0", "False", "false", ""):
        return None
    st = auth_settings()
    if isinstance(st, dict) and st.get("mailer_autoconfirm") is True:
        return _error("ERR_AUTH", "New accounts get keys again once the sign-in service asks every new account to confirm its email "
                      "address. Try again later or write to hello@patentref.io.", status.HTTP_503_SERVICE_UNAVAILABLE, 3600)
    try:
        code, user = _supabase_get("/auth/v1/user", token)
    except OSError as exc:
        log.warning("Supabase user record not read: %s", exc.__class__.__name__)
        code, user = 0, None
    if code in (401, 403):
        return _error("ERR_AUTH", "The sign-in service did not accept the token; sign in again", status.HTTP_401_UNAUTHORIZED)
    if code != 200 or not isinstance(user, dict):
        return _error("ERR_AUTH", "The sign-in service did not answer, so the email address could not be checked. Try again in a "
                      "minute.", status.HTTP_503_SERVICE_UNAVAILABLE, 60)
    if str(user.get("id") or "") != str(claims.get("sub") or "") or \
            str(user.get("email") or "").lower() != str(claims.get("email") or "").lower():
        return _error("ERR_AUTH", "The sign-in service names another account for this token; sign in again", status.HTTP_401_UNAUTHORIZED)
    if not user.get("email_confirmed_at"):
        return _error("ERR_AUTH", "Confirm the email address with the link in the sign-up mail, then ask for the key again",
                      status.HTTP_403_FORBIDDEN)
    return None


# ---- 3 to 5. the counters
def _take(scope, duration, subject, limit, now):
    """((subject, window) taken, seconds to the end of the window), or (None, seconds) when the window is used up."""
    window, wait = ratelimit.minute_window(scope, duration, now)
    count = ratelimit.bump(ratelimit.WINDOW_TABLE, subject, "win", window, limit)
    if count is None:
        return None, wait
    if count == 1:
        ratelimit.drop_old_windows(subject, window)
    return (subject, window), wait


def _give_back(taken):
    for subject, window in taken:
        ratelimit.refund(ratelimit.WINDOW_TABLE, subject, "win", window)


def mint_allowance(user_id, now=None):
    """None when the account may mint or rotate a key now, else 429 ERR_SIGNUP_LIMIT (item 3)."""
    limit = int(setting("LAPSE_KEY_MINTS_PER_ACCOUNT_DAILY", 10))
    got, wait = _take(SCOPE_MINT, DAY, "user:" + str(user_id), limit, time.time() if now is None else now)
    if got is None:
        return _limit_response(wait, f"This account has minted or rotated {limit} keys today; try again after the Retry-After seconds")
    return None


def new_account_check(email, address, now=None):
    """None when a new account may have its key, else the answer to send (item 4); the counters a refusal took are given back."""
    now = time.time() if now is None else now
    domain = email_domain(email)
    if not domain or "." not in domain:
        return _error("ERR_AUTH", "The token carries no email address", status.HTTP_403_FORBIDDEN)
    if is_disposable(domain):
        return _error("ERR_AUTH", f"Sign-ups from disposable email domains are not accepted ({domain})", status.HTTP_403_FORBIDDEN)
    public = is_public_mail(domain)
    day = int(setting("LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY", 200) if public else setting("LAPSE_SIGNUP_DOMAIN_DAILY", 20))
    plan = [(SCOPE_SIGNUP, DAY, "domain:" + domain, day,
             f"Sign-up limit reached for the domain {domain}: {day} new accounts a day")]
    if not public:
        d30 = int(setting("LAPSE_SIGNUP_DOMAIN_30D", 40))
        plan.append((SCOPE_SIGNUP_30D, DAYS_30, "domain30:" + domain, d30,
                     f"Sign-up limit reached for the domain {domain}: {d30} new accounts in 30 days"))
    if address and not shared_address(address):
        per = int(setting("LAPSE_SIGNUP_ADDRESS_DAILY", 3))
        plan.append((SCOPE_SIGNUP_ADDR, DAY, "addr:" + address, per,
                     f"Sign-up limit reached for this network address: {per} new accounts a day"))
    taken = []
    for scope, duration, subject, limit, reason in plan:
        got, wait = _take(scope, duration, subject, limit, now)
        if got is None:
            _give_back(taken)
            return _limit_response(wait, reason)
        taken.append(got)
    return None


def count_attempt(email, address, now=None):
    """One more key asked for from this email domain and this client address today (item 5), whatever the answer."""
    now = time.time() if now is None else now
    domain = email_domain(email)
    subjects = []
    if domain:
        subjects.append(("burst:p:" if is_public_mail(domain) else "burst:d:") + domain)
    if address and not shared_address(address):
        subjects.append("burst:a:" + address)
    for subject in subjects:
        try:
            _take(SCOPE_BURST, DAY, subject, None, now)
        except Exception:  # noqa: BLE001 - a counter for the alert never stops a sign-up
            log.warning("key-burst counter not written", exc_info=True)
