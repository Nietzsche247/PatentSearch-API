"""Lapse local settings: SQLite for Django's own tables, SQLite search backend, no Redis/MySQL/ES/OAuth.

  set DJANGO_SETTINGS_MODULE=pvapi.settings.lapse_local
  python manage.py migrate && python manage.py createcachetable
  python manage.py runserver 127.0.0.1:8765

Env overrides: LAPSE_SQLITE_PATH (search DB), LAPSE_DJANGO_DB, LAPSE_BACKEND (sqlite|elasticsearch),
LAPSE_THROTTLE_RATE (default upstream 45/m), LAPSE_USAGE_LOG (sqlite|none|redis),
LAPSE_ALLOWED_HOSTS (public hostnames, comma separated), LAPSE_BEHIND_PROXY=1 (trust X-Forwarded-Proto/Host),
SUPABASE_URL, SUPABASE_ANON_KEY (accounts), LAPSE_FREE_MONTHLY_LIMIT (1000), LAPSE_FREE_MINUTE_LIMIT (45), LAPSE_DATA_VERSION.
"""
import os
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
_DATA = Path(os.environ.get("LAPSE_DATA_DIR", _REPO.parent / "data"))

# base.py / databases.py read these unconditionally; give harmless local defaults
for _k, _v in {
    "DJANGO_SECRET_KEY": "lapse-local-not-secret",
    "MYSQL_DATABASE": "unused", "MYSQL_USER": "unused", "MYSQL_PASSWORD": "unused", "MYSQL_HOST": "unused",
    "ELASTIC_HOST": "http://localhost", "ELASTIC_USER": "", "ELASTIC_PASSWORD": "",
    "SOCIAL_AUTH_GOOGLE_OAUTH2_KEY": "", "SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET": "",
    "REDIS_HOST": "localhost", "REDIS_PORT": "6379",
}.items():
    os.environ.setdefault(_k, _v)

from pvapi.settings.base import *  # noqa: E402,F403
from pvapi.settings.base import ALLOWED_HOSTS, INSTALLED_APPS, LOGGING, MIDDLEWARE, REST_FRAMEWORK  # noqa: E402

DEBUG = os.environ.get("LAPSE_DEBUG", "0") == "1"
# No Google login (independent audit 5, B14): upstream's GoogleOAuth2 backend is dropped, and lapse_accounts/root_urls.py
# serves neither social-auth's routes nor the Django admin. Accounts run on Supabase (lapse_accounts/supabase_jwt.py).
AUTHENTICATION_BACKENDS = ("django.contrib.auth.backends.ModelBackend",)
ALLOWED_HOSTS = ALLOWED_HOSTS + ["127.0.0.1", "localhost", "testserver"]
# Public hostnames behind the reverse proxy, comma separated (LAPSE_ALLOWED_HOSTS=patentref.io,patentref.com)
ALLOWED_HOSTS += [h.strip() for h in os.environ.get("LAPSE_ALLOWED_HOSTS", "").split(",") if h.strip()]
# Behind Caddy, which terminates TLS and sets X-Forwarded-Proto; lets Django build https links
LAPSE_BEHIND_PROXY = os.environ.get("LAPSE_BEHIND_PROXY", "0") == "1"  # also: believe X-Forwarded-For from LAPSE_TRUSTED_PROXIES (gate 5.6)
if LAPSE_BEHIND_PROXY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("LAPSE_DJANGO_DB", str(_DATA / "django.sqlite3")),
        # Eight gunicorn workers write this file (throttle counters, the monthly count, the DatabaseCache).
        # IMMEDIATE makes every transaction.atomic() take the write lock at BEGIN, so a write inside it waits
        # for the busy timeout instead of failing at once at the lock upgrade (that failure is what made
        # DatabaseCache drop throttle writes under load, PatentRef gate 5.10 fix of 2026-10-06).
        "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": int(os.environ.get("LAPSE_DJANGO_DB_TIMEOUT", "20"))},
    }
}

# Headers for the documented 501 on deferred endpoints, and X-Data-Version on every response (API/lapse_errors.py)
# Release AL (PatentRef 1.29.0): the outermost adds the Link header of lapse_accounts/link_headers.py to the JSON and text answers
MIDDLEWARE = ["lapse_accounts.link_headers.LinkHeadersMiddleware", "API.lapse_errors.ProblemDetailsMiddleware",
              "API.lapse_errors.DataVersionMiddleware", "API.lapse_errors.LapseErrorHeadersMiddleware"] + list(MIDDLEWARE)
# Agent plumbing at the site root (PatentRef gate 2.11, lapse_accounts/public.py): the files come from the
# patentref repo clone on the box; LICENSES.md also feeds the page footers (checklist 1.11).
LAPSE_PUBLIC_DIR = os.environ.get("LAPSE_PUBLIC_DIR", "/srv/lapse/public")
# The patentref clone whose `lapse.expiry` is the one status engine (API/lapse_group.py), and the Lapse catalog
# attached read-only beside the search snapshot for the `lapse` group and the verdict tool (gates 1.7, 2.9, 2.12)
LAPSE_REPO_DIR = os.environ.get("LAPSE_REPO_DIR", "/srv/lapse")
LAPSE_CATALOG_PATH = os.environ.get("LAPSE_CATALOG_PATH", "/data/lapse/snapshot_current.db")
# The long-text file (claims, brief summaries, detail and drawing descriptions; PatentRef 1.6), attached read-only
# as `txt` beside the search snapshot; a missing file means the four text endpoints answer the documented 501
LAPSE_TEXT_PATH = os.environ.get("LAPSE_TEXT_PATH", "/data/api/text_current.db")
# The S1-D structure file (release AG, gate S1D.4; API/lapse_structure_s1d.py): the term-to-patent index and the stated
# units of every patent, built once by s1d 0.3.2 (s1d-11) from the long-text file 20261110.1, opened read only where it
# lies (never copied or moved); a missing file means names_same_part and the units query answer 501 ERR_NO_STRUCTURE_FILE.
# The default is what patentref-us1 runs (a reload does not reread env.sh).
LAPSE_STRUCTURE_PATH = os.environ.get("LAPSE_STRUCTURE_PATH", "/data/s1d_corpus/structure_20261110.1_s1d-11.db")
# The share of the patents in the structure file above which a part takes no part in names_same_part: 0.002 (0.2 percent,
# s1d's DF_SHARE, the S1D.2 decision), or 0.0002 (0.02 percent, the fallback) should cold lookups pass 300 ms at p95.
LAPSE_S1D_DF_SHARE = float(os.environ.get("LAPSE_S1D_DF_SHARE", "0.002"))
LAPSE_LICENSES_PATH = os.environ.get("LAPSE_LICENSES_PATH", "/srv/lapse/LICENSES.md")
# The legal pages at /docs/legal/ (PatentRef 5.11 and 5.12, lapse_accounts/legal.py): the Markdown in the patentref clone
LAPSE_LEGAL_DIR = os.environ.get("LAPSE_LEGAL_DIR", str(Path(LAPSE_REPO_DIR) / "docs" / "legal"))
# The terms gate of the key sign-up (PatentRef 5.11, lapse_accounts/views.py): the version of docs/legal/terms.md an account must
# accept before a key is minted; the same value as the registry's terms gate (registry/py/patentref_registry/terms.py)
LAPSE_TERMS_VERSION = os.environ.get("LAPSE_TERMS_VERSION", "beta-2")
# Outbound mail rules (PatentRef 5.16, lapse_accounts/mail.py): the suppression and unsubscribe state, the public base of
# the unsubscribe URLs, and the file holding Resend's webhook signing secret (read on every request; absent: 503)
LAPSE_EMAIL_DB = os.environ.get("LAPSE_EMAIL_DB", str(_DATA / "email.sqlite3"))
LAPSE_PUBLIC_BASE = os.environ.get("LAPSE_PUBLIC_BASE", "https://patentref.io")
LAPSE_RESEND_WEBHOOK_SECRET_FILE = os.environ.get("LAPSE_RESEND_WEBHOOK_SECRET_FILE", "/data/lapse/secrets/resend_webhook_secret.txt")
# The waitlist (wave 4 Q1, lapse_accounts/waitlist.py): its own SQLite file apart from the account database, the Resend relay
# settings the registry outbox uses (read at send time, so no restart), and the post caps per client address and email domain.
# The defaults are what patentref-us1 runs: the API only reloads, and a reload does not reread env.sh.
LAPSE_WAITLIST_DB = os.environ.get("LAPSE_WAITLIST_DB", str(_DATA / "waitlist.sqlite3"))
LAPSE_MAIL_ENV_FILE = os.environ.get("LAPSE_MAIL_ENV_FILE", "/data/registry/mail.env")
LAPSE_WAITLIST_IP_HOURLY = int(os.environ.get("LAPSE_WAITLIST_IP_HOURLY", "5"))
LAPSE_WAITLIST_DOMAIN_DAILY = int(os.environ.get("LAPSE_WAITLIST_DOMAIN_DAILY", "200"))
# The posted date of each legal document version served with {{posted}} and {{effective}} (release wave4-Q,
# lapse_accounts/legal.py): the day the deploy recorded it went live (manage.py legal_posted --stamp). In the nightly
# backup set beside the account database (patentref ops/backup.sh).
LAPSE_LEGAL_POSTED_FILE = os.environ.get("LAPSE_LEGAL_POSTED_FILE", str(_DATA / "legal_posted.json"))

# Search backend seam (API/search.py:get_searcher)
LAPSE_BACKEND = os.environ.get("LAPSE_BACKEND", "sqlite")
LAPSE_SQLITE = {
    "path": os.environ.get("LAPSE_SQLITE_PATH", str(_DATA / "sample.db")),
    # per-statement ceiling (a progress handler interrupts the statement; the request then answers 500 ERR_ES like an
    # ES timeout); 20 s since gate 5.6, was 60; the per-request budget LAPSE_REQUEST_BUDGET below caps page plus count
    "timeout": int(os.environ.get("LAPSE_SQLITE_TIMEOUT", "20")),
    # per-connection page cache (KB) and mmap window; the OS page cache does the heavy lifting on a
    # 140 GB file, this is the working set one query touches (PatentRef 2.10)
    "cache_kb": int(os.environ.get("LAPSE_SQLITE_CACHE_KB", "400000")),
    "mmap_bytes": int(os.environ.get("LAPSE_SQLITE_MMAP", str(1 << 30))),
    # shared total_hits memo (a small SQLite file every worker reads and writes); "none" turns it off
    "count_cache": (lambda v: None if v.lower() == "none" else v)(
        os.environ.get("LAPSE_COUNT_CACHE", str(_DATA / "count_cache.sqlite3"))),
    "count_cache_min_ms": float(os.environ.get("LAPSE_COUNT_CACHE_MIN_MS", "20")),
}

# Usage logging without Redis (API/UsageLogging.py)
USAGE_LOG_BACKEND = os.environ.get("LAPSE_USAGE_LOG", "sqlite")
USAGE_LOG_SQLITE_PATH = os.environ.get("LAPSE_USAGE_LOG_PATH", str(_DATA / "usage_log.sqlite3"))

# Accounts (checklist 5.10): Supabase Auth is the identity system; keys are minted from it (lapse_accounts/).
# SUPABASE_URL and SUPABASE_ANON_KEY come from the server's env file; the anon key is public by design
# (it is what the browser uses). The service_role key is never read by this app.
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_JWKS_URL = os.environ.get("SUPABASE_JWKS_URL", f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json" if SUPABASE_URL else "")
SUPABASE_JWT_ISSUER = os.environ.get("SUPABASE_JWT_ISSUER", f"{SUPABASE_URL}/auth/v1" if SUPABASE_URL else "")
# Free tier: requests per UTC calendar month and per minute (the per-minute figure is upstream's 45/m)
LAPSE_FREE_MONTHLY_LIMIT = int(os.environ.get("LAPSE_FREE_MONTHLY_LIMIT", "1000"))
LAPSE_FREE_MINUTE_LIMIT = int(os.environ.get("LAPSE_FREE_MINUTE_LIMIT", "45"))
# Fallback data_version for a search database with no `_lapse_build.data_version` row (files built before the
# refresh runner); otherwise the version comes from the served file (API/search_sqlite.py read_data_version)
LAPSE_DATA_VERSION = os.environ.get("LAPSE_DATA_VERSION", "")
INSTALLED_APPS = list(INSTALLED_APPS) + ["django.contrib.humanize", "lapse_accounts"]  # humanize: the status page
ROOT_URLCONF = "lapse_accounts.root_urls"
# RequestLogMiddleware first, so its clock covers everything below it (gate 5.4 dashboard)
MIDDLEWARE = ["lapse_accounts.requestlog.RequestLogMiddleware"] + MIDDLEWARE + ["lapse_accounts.middleware.MeteringMiddleware", "lapse_accounts.abuse.AbuseLimitMiddleware"]
# Release AO (PatentRef 1.32.0): the hosted MCP server's keyless lane, last so every other middleware handles its requests as
# usual (lapse_accounts/keyless_lane.py): the header X-PatentRef-Keyless from these addresses only (the box itself; the web
# server's container speaks from its own network and removes the header from every request it passes on)
MIDDLEWARE = MIDDLEWARE + ["lapse_accounts.keyless_lane.KeylessLaneMiddleware"]
LAPSE_KEYLESS_LANE_FROM = tuple(a.strip() for a in os.environ.get("LAPSE_KEYLESS_LANE_FROM", "127.0.0.1,::1").split(",") if a.strip())
# Release AO: the hosted MCP server's config file (patentref-mcp hosted mode; ops/mcp/hosted.json of the patentref repo, installed
# by ops/mcp/install.sh), read by the Agents page for the numbers of the keyless allowance; absent: the page leaves them out
LAPSE_MCP_HOSTED_CONFIG = os.environ.get("LAPSE_MCP_HOSTED_CONFIG", "/etc/patentref-mcp/hosted.json")
LAPSE_REQUEST_LOG = os.environ.get("LAPSE_REQUEST_LOG", "1") == "1"   # per-request rows (ts, status, ms, prefix, path) in the usage-log file
# Status page inputs (lapse_accounts/status.py); defaults are the box paths from ops/refresh.md and ops/backup.md
LAPSE_STATUS_PATHS = {
    "lapse_data": os.environ.get("LAPSE_DATA", "/data/lapse"),
    "api_dir": os.environ.get("LAPSE_DATA_DIR", "/data/api"),
    "backup_journal": os.environ.get("PATENTREF_BACKUP_DIR", "/data/backups") + "/backup_journal.jsonl",
}
# The service's own keys beyond the operator key (LAPSE_API_KEY_FILE), left out of the status page's API figures and the
# structure layer's usage counter (lapse_accounts/status.py own_key_prefixes): the GitHub probe's key file (its first line
# is the key) and the 5.10 beta test account's env file (its BETA_TEST_API_KEY line). Each is read inside the process; no
# key or prefix is printed or logged. A missing file leaves that key's requests counted (in tests the folder is a scratch
# one, so nothing is there).
LAPSE_OWN_KEY_EXTRA_FILES = [str(_DATA / "probe_key.txt"), (str(_DATA / "beta_test_account.env"), "BETA_TEST_API_KEY")]
# Release AG: the keys of accounts on the operator's own email domains are the service's own too (his test keys), left out
# of the same figures (lapse_accounts/status.py own_key_prefixes); matched on the whole domain after the @, any case.
LAPSE_OWN_ACCOUNT_DOMAINS = tuple(d.strip().lower() for d in os.environ.get(
    "LAPSE_OWN_ACCOUNT_DOMAINS", "omnipoolbuilders.com,omnipools.com,dmtcode.com,patentref.io").split(",") if d.strip())
# Release AH: every key with a name the service's own tools give their keys is the service's own too, revoked ones included
# (lapse_tools/create_test_key.py names the operator key lapse-local-test; the GitHub probe's key is uptime-probe), so a key
# minted anew under such a name is left out at once; and the operator's own list (one email address or key prefix a line, no
# key; absent: nothing) names his keys on other addresses, such as a personal mailbox (lapse_accounts/status.py own_key_rules).
LAPSE_OWN_KEY_NAMES = ("lapse-local-test", "uptime-probe")
LAPSE_OWN_KEYS_LIST = os.environ.get("LAPSE_OWN_KEYS_LIST", str(_DATA / "own_keys.txt"))
# Release AH: the daily counts of client kinds (lapse_accounts/clients.py: a browser, an AI agent, a crawler, a known tool, the
# PatentRef MCP server or an agent skill by name and version, read from each request's User-Agent; counts only, no User-Agent
# text, no address) stay OFF until the privacy policy names them. A constant, not an environment variable (the audit of
# 2026-11-23, S2): no env.sh line and no restart can turn them on; a release that changes this line does.
LAPSE_CLIENT_COUNTS = False
# The on-demand extraction trial (structure layer S1.1; API/lapse_extract.py, the patentref clone's lapse.extract): its
# folder (config.json, the KILL file, the jobs and results database, the daily spend log, the quality reports) and the
# model provider's key file (one line EXTRACT_API_KEY=<key>, mode 600; only the worker reads it). Off while config.json does
# not turn it on or the key file is not there; nothing is written while it is off (in the suites both are in the scratch
# folder, so no suite reads the box's).
LAPSE_EXTRACT_DIR = os.environ.get("LAPSE_EXTRACT_DIR", str(_DATA / "extract"))
LAPSE_EXTRACT_KEY_FILE = os.environ.get("LAPSE_EXTRACT_KEY_FILE", str(_DATA / "extract.env"))

# Throttles (lapse_accounts/throttling.py): upstream's per-minute key throttle with the rate chosen per key
# (account keys: the plan's per-minute allowance, 45/m for Free; keys without an account: LAPSE_THROTTLE_RATE,
# upstream's 45/m by default), then the Free-tier monthly cap, plus a per-IP rate on the account endpoints
REST_FRAMEWORK = dict(REST_FRAMEWORK)
REST_FRAMEWORK["DEFAULT_CONTENT_NEGOTIATION_CLASS"] = "API.lapse_errors.ProblemAwareNegotiation"  # Accept: application/problem+json is JSON to DRF (gate 2.11)
REST_FRAMEWORK["DEFAULT_THROTTLE_CLASSES"] = [
    "lapse_accounts.throttling.PlanKeyThrottle",
    "lapse_accounts.throttling.MonthlyKeyThrottle",
    "lapse_accounts.throttling.IPCeilingThrottle",
    "lapse_accounts.throttling.AddressDayThrottle",   # release AS: keyed requests per client address per UTC day, all account keys
    "lapse_accounts.throttling.InflightThrottle",
]
REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"] = {
    "key": os.environ.get("LAPSE_THROTTLE_RATE", "45/m"),
    "meta": os.environ.get("LAPSE_META_THROTTLE_RATE", "30/m"),
    "ip": "300/m",  # the number itself comes from LAPSE_IP_PER_MINUTE below; this entry only satisfies DRF's rate parser
    "ipday": "1000/day",  # release AS: the number comes from LAPSE_IP_PER_DAY below; this entry only satisfies DRF's rate parser
    "page": os.environ.get("LAPSE_PAGE_THROTTLE_RATE", "240/m"),   # release AS: the record pages /p/<patent_id>/, per IP, their own counter
}

# Abuse limits (PatentRef checklist 5.6; lapse_accounts/abuse.py, lapse_accounts/throttling.py, API/lapse_cost.py).
# Every number is recorded with its reason in the patentref repo's decisions.md.
LAPSE_TRUSTED_PROXIES = os.environ.get("LAPSE_TRUSTED_PROXIES", "127.0.0.1,::1,172.16.0.0/12")  # whose X-Forwarded-For is believed: loopback and docker networks (the Caddy container is on a compose network, 172.18.0.x on patentref-us1)
LAPSE_NOKEY_PER_MINUTE = int(os.environ.get("LAPSE_NOKEY_PER_MINUTE", "60"))      # keyless or invalid-key requests per IP per clock minute
LAPSE_IP_PER_MINUTE = int(os.environ.get("LAPSE_IP_PER_MINUTE", "300"))            # admitted keyed requests per IP per clock minute, all keys
LAPSE_INFLIGHT_PER_KEY = int(os.environ.get("LAPSE_INFLIGHT_PER_KEY", "4"))        # requests running at once per key
LAPSE_INFLIGHT_PER_IP = int(os.environ.get("LAPSE_INFLIGHT_PER_IP", "8"))          # requests running at once per IP
LAPSE_MAX_QUERY_STRING = int(os.environ.get("LAPSE_MAX_QUERY_STRING", "16384"))    # bytes
# bytes: the figure of Caddy's request_body max_size 64KB, which Caddy counts as 64,000 bytes. Not above it: a body the edge
# refuses must be one the app drains before it answers (lapse_accounts/abuse.py drain), or a keyless 64,001 to 65,536-byte
# POST from a slow client got the view's 403 before Caddy's 413, the answer race of gate 5.6 (docs71 outside check, 2026-10-25)
LAPSE_MAX_BODY = int(os.environ.get("LAPSE_MAX_BODY", "64000"))
LAPSE_MAX_Q_BYTES = int(os.environ.get("LAPSE_MAX_Q_BYTES", "16384"))              # bytes of the q JSON
DATA_UPLOAD_MAX_MEMORY_SIZE = LAPSE_MAX_BODY                                       # Django's own backstop for bodies without a Content-Length
LAPSE_QUERY_COST_LIMIT = int(os.environ.get("LAPSE_QUERY_COST_LIMIT", "100"))      # API/lapse_cost.py units; above it the query is refused with 400 ERR_Q
LAPSE_QUERY_MAX_DEPTH = int(os.environ.get("LAPSE_QUERY_MAX_DEPTH", "8"))          # nesting of _and/_or/_not
LAPSE_QUERY_MAX_CRITERIA = int(os.environ.get("LAPSE_QUERY_MAX_CRITERIA", "64"))   # leaf criteria in one q (a set of ids counts once; any other list value once per element)
LAPSE_REQUEST_BUDGET = int(os.environ.get("LAPSE_REQUEST_BUDGET", "30"))           # seconds of SQLite time one request may use (page plus count)
LAPSE_TEXT_SCAN_MAX_ROWS = int(os.environ.get("LAPSE_TEXT_SCAN_MAX_ROWS", "20000")) # rows of a long-text table a _contains, range or empty _begins may read without a patent_id in its _and; above it 400 ERR_Q (API/search_sqlite.py scan_guard)
# Sign-up limits (lapse_accounts/signup_limits.py since release AS): new accounts (an account's key when it has none) per email
# domain per UTC day, and known disposable domains refused
LAPSE_SIGNUP_DOMAIN_DAILY = int(os.environ.get("LAPSE_SIGNUP_DOMAIN_DAILY", "20"))
# Release AS (PatentRef 1.33.0), the key farm of December 2026 (86 Free keys on one domain from 4 cloud addresses): the box's own
# list of throwaway domains (one a line, # comments; read again when it changes; absent: nothing) beside the maintained list
# lapse_accounts/disposable_domains.txt, so a domain can be refused without a release
LAPSE_DISPOSABLE_DOMAINS_FILE = os.environ.get("LAPSE_DISPOSABLE_DOMAINS_FILE", str(_DATA / "disposable_domains_extra.txt"))
LAPSE_SIGNUP_DOMAIN_30D = int(os.environ.get("LAPSE_SIGNUP_DOMAIN_30D", "40"))                 # new accounts per domain per 30 days (not a public mail service)
LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY = int(os.environ.get("LAPSE_SIGNUP_PUBLIC_DOMAIN_DAILY", "200"))  # new accounts a day on gmail.com and the like
LAPSE_SIGNUP_ADDRESS_DAILY = int(os.environ.get("LAPSE_SIGNUP_ADDRESS_DAILY", "3"))            # new accounts per client address per UTC day
LAPSE_KEY_MINTS_PER_ACCOUNT_DAILY = int(os.environ.get("LAPSE_KEY_MINTS_PER_ACCOUNT_DAILY", "10"))  # keys minted or rotated per account per UTC day
LAPSE_REQUIRE_CONFIRMED_EMAIL = os.environ.get("LAPSE_REQUIRE_CONFIRMED_EMAIL", "1")            # a new account's key needs its email confirmed (Supabase Auth)
# keyed requests per client address per UTC day across all account keys (throttling.AddressDayThrottle); 0: the Free plan's
# monthly allowance (LAPSE_FREE_MONTHLY_LIMIT)
LAPSE_IP_PER_DAY = int(os.environ.get("LAPSE_IP_PER_DAY", "0"))
# addresses many people share, beside the trusted proxies and the AI platforms' networks of LAPSE_MCP_HOSTED_CONFIG: not counted per
# address (comma separated networks)
LAPSE_SHARED_ADDRESSES = os.environ.get("LAPSE_SHARED_ADDRESSES", "")

# Console-only logging (upstream writes to <repo>/logs/django.log)
for _name, _logger in LOGGING["loggers"].items():
    _logger["handlers"] = ["console"]
LOGGING["handlers"].pop("logfile", None)

STATIC_ROOT = str(_DATA / "static")
CELERY_BROKER_URL = "memory://"
