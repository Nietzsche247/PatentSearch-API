"""Health route and the public status page (PatentRef gate 5.4).

  GET /api/v1/meta/health/      no auth, no throttle, no search query: {"ok", "version", "data_version", "db",
                                "time", "text_data_version", "patentref_version", "structure_text_data_version",
                                "structure_grants_lacking"} (version is the fork's commit, patentref_version the
                                /srv/lapse commit, both for the 5.2 pin guard; the last two, release AH, say which
                                long-text file the S1-D structure file was built from and how many grants of the
                                text in service it has no rows for); 200 when the served search file opens and
                                answers a one-row read, 503 otherwise. This is what the external probe and the
                                on-box watchdog call.
  GET /api/v1/meta/status/      the public status page (HTML, phone width, dark mode); the same figures as
                                JSON at /api/v1/meta/status.json. Built from:
    - request_log in the usage-log file (lapse_accounts.requestlog): counts, error rates, p50 and p95 for
      the last 24 hours and 30 days;
    - the external probe history mirrored to the box by the watchdog (ops/systemd/watchdog.sh in the
      patentref repo) from the public status repository: uptime since the 5.8 clock started;
    - the UptimeRobot check of the health route, mirrored by the same watchdog (ops/uptime/uptimerobot.py in
      the patentref repo, GET calls with a read-only key): its state, last check time and interval;
    - release AM: the keyed check the box runs every 15 minutes on its own timer (ops/systemd/keyed_check.py in the
      patentref repo), from the small file it writes: its last run and the runs of the last 24 hours;
    - the refresh runner's state (refresh_state.json, the newest refresh_check log, snapshot_next.json,
      snapshot_current.json);
    - the nightly backup journal, the watchdog state and the alerts log;
    - disk and memory headroom read live.
  Everything is computed at most once a minute per worker (the 30-day request figures at most every 10 minutes,
  figures_30d) and served with Cache-Control max-age=60. Past the minute the request that finds the answer old computes
  the next one itself while the worker's other requests get the answer it holds; no thread is started, and an answer
  10 minutes old is never served: the page and status.json answer 503 until one is computed (cached()).
  Both public forms go through public_view(): no server paths, desk ids, disk or memory sizes, host names
  or load figures reach a keyless reader (2.11 re-audit 2026-10-08).

Uptime rule (ops/monitoring.md in the patentref repo): probes are scheduled every 5 minutes on GitHub's network (GitHub
runs a scheduled workflow late or skips it, so the probes counted vary: 4 in the 24 hours before 2026-12-05 21:20 UTC);
the span between two consecutive failed probes counts as down; a lone failed probe between two passes counts as nothing;
uptime = 1 - down minutes / minutes elapsed since the clock started. Since 2026-10-15 the uptime figure is UptimeRobot's
(official_uptime). Release AM (PatentRef 1.30.0): the page says the probe is scheduled, not that it runs, every 5 minutes
(status.json: uptime.schedule_note), and shows the box's own keyed check (keyed_check_figures) as its own line.
"""
import copy
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET, require_safe

from lapse_accounts import public

log = logging.getLogger("lapse_accounts")

CACHE_SECONDS = 60
FIGURES_30D_SECONDS = 600  # the 30-day request figures (nine scans of the request log, about 3.5 s on the box) are kept 10 minutes
BUSY_SECONDS = 120  # a computation holding the busy flag this long is taken to be stuck: the next request takes the flag over
STALE_SECONDS = 600  # an answer this old is stale and never served; the page and status.json answer 503 until one is computed
WAIT_SECONDS = 30  # how long a request with no answer under STALE_SECONDS waits for the computation another request runs
UNAVAILABLE = "status temporarily unavailable"
ALERTS_SENTENCE = "{n} alert(s) open on the box."  # status.json's state sentence when open alerts are the only reason (unchanged)
UPTIME_CLOCK_START = "2026-10-06T03:47:00Z"  # checklist 5.8: the weekly refresh task went live
PROBE_CADENCE_MIN = 5
MAX_DOWN_SPAN_MIN = 3 * PROBE_CADENCE_MIN  # a gap longer than this between two failed probes is a missing run, not an outage
EXTERNAL_FRESH_MIN = 15  # the UptimeRobot mirror is read every 2 minutes; a reading older than this is shown as stale
# decisions.md 2026-10-15: UptimeRobot is the official outside observer of the 5.8 clock from its first up state on the
# health route (2026-10-15 02:57:08 UTC); the GitHub probe history counts before that moment.
OBSERVER_SWITCH = "2026-10-15T02:57:08Z"
# release AM (PatentRef 1.30.0): GitHub runs the probe's schedule late or skips it (on this quiet repository it ran 4 times in the
# 24 hours before 2026-12-05 21:20 UTC), so the page says the probe is scheduled every PROBE_CADENCE_MIN minutes, not that it
# runs so; status.json says the same in uptime.schedule_note
PROBE_SCHEDULE_NOTE = (f"scheduled every {PROBE_CADENCE_MIN} minutes; GitHub often runs the probe late or skips it, so the probes "
                       "counted vary; the uptime figure is uptime_official, UptimeRobot's since switch_at")
# release AM: the box's own keyed check (patentref ops/systemd/keyed_check.py on patentref-keyed-check.timer), one keyed query a
# run every KEYED_CADENCE_MIN minutes (the coordinator, 2026-12-05: every 15 minutes, 96 a day, with the operator key, which has no
# monthly cap and whose requests no figure counts: lapse_accounts/tests/test_keyed_check_counts.py); a last run older than KEYED_FRESH_MIN minutes
# (three runs missed) is shown as stale
KEYED_CADENCE_MIN = 15
KEYED_FRESH_MIN = 45

_lock = threading.Lock()
_computed = threading.Condition(_lock)  # notified when a computation ends, with a new answer or without one
_cache = {"at": 0.0, "data": None}  # cached() adds "busy" (the computation running: its start and token) and "failed"
_figures_30d = {"at": 0.0, "path": None, "data": None}
_version_cache = {}


def paths():
    p = getattr(settings, "LAPSE_STATUS_PATHS", {})
    data = p.get("lapse_data", "/data/lapse")
    api = p.get("api_dir", "/data/api")
    return {
        "request_log": getattr(settings, "USAGE_LOG_SQLITE_PATH", ""),
        "probe_history": p.get("probe_history", f"{data}/status_mirror/history.json"),
        "uptimerobot": p.get("uptimerobot", f"{data}/status_mirror/uptimerobot.json"),
        "keyed_check": p.get("keyed_check", f"{data}/keyed_check/keyed_check.json"),   # release AM: the box's own keyed check
        "refresh_state": p.get("refresh_state", f"{data}/refresh_state.json"),
        "refresh_logs": p.get("refresh_logs", f"{data}/logs"),
        "next_sidecar": p.get("next_sidecar", f"{api}/snapshot_next.json"),
        "current_sidecar": p.get("current_sidecar", f"{api}/snapshot_current.json"),
        "backup_journal": p.get("backup_journal", "/data/backups/backup_journal.jsonl"),
        "alerts": p.get("alerts", f"{data}/reports/alerts.jsonl"),
        "watchdog_state": p.get("watchdog_state", f"{data}/reports/watchdog_state.json"),
        "disks": p.get("disks", ["/", "/data"]),
    }


def now_utc():
    return datetime.now(timezone.utc)


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, AttributeError):
            return None


def _git_short(repo):
    try:
        out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def code_version():
    """Short commit of the fork serving this process, read once with git (the repo directory is the
    parent of the package); 'unknown' when git or the repo is not there."""
    if "v" not in _version_cache:
        _version_cache["v"] = _git_short(Path(__file__).resolve().parent.parent)
    return _version_cache["v"]


def patentref_version():
    """Short commit of the patentref clone this server reads (LAPSE_REPO_DIR, /srv/lapse on the box: the
    expiry engine, public/ and LICENSES.md), read once a minute so a pull without a reload still shows.
    The pin-drift guard (patentref ops/check_pins.py, checklist 5.2) compares it with ops/deploy.pins."""
    now = time.time()
    hit = _version_cache.get("p")
    if hit and now - hit[0] < 60:
        return hit[1]
    repo = getattr(settings, "LAPSE_REPO_DIR", None) or os.environ.get("LAPSE_REPO_DIR", "/srv/lapse")
    v = _git_short(repo)
    _version_cache["p"] = (now, v)
    return v


def db_check():
    """(ok, data_version, detail): open the served search file read-only and read one row from the patent
    index; never a query a client could make expensive."""
    try:
        from API.search_sqlite import LapseSQLiteSearch

        s = LapseSQLiteSearch.from_django_settings()
        con = s.connection()
        row = con.execute("SELECT tbl FROM _lapse_indices WHERE idx='patents'").fetchone()
        if row is None:
            return False, s.data_version(), "no patents index"
        con.execute(f'SELECT 1 FROM "{row[0]}" LIMIT 1').fetchone()
        return True, s.data_version(), "ok"
    except Exception as exc:  # any failure is a 503 with the class name, no internals
        return False, getattr(settings, "LAPSE_DATA_VERSION", "") or "", exc.__class__.__name__


def text_version():
    """The attached long-text file's data_version (PatentRef 1.6), or None when the box serves none."""
    try:
        from API.search_sqlite import LapseSQLiteSearch

        return LapseSQLiteSearch.from_django_settings().text_data_version()
    except Exception:  # noqa: BLE001
        return None


def structure_fields():
    """Release AH (PatentRef 1.25.0): the S1-D structure file's own text data version (the long-text file it was built from)
    and how many grants of the long-text file in service it has no rows for (API/lapse_structure_s1d.py structure_gap, read
    from the two files' bookkeeping); both null without a structure file, the count null when it cannot be told."""
    try:
        from API.lapse_structure_s1d import structure_gap

        stv, lacking = structure_gap()
    except Exception:  # noqa: BLE001 - the health route answers on its own checks
        stv, lacking = None, None
    return {"structure_text_data_version": stv, "structure_grants_lacking": lacking}


@require_safe
def health(request):
    """GET answers the JSON body; HEAD the same status and headers with no body (UptimeRobot's HTTP check sends HEAD
    ahead of GET: until 2026-10-15 that was a 405 and every check fell back to a second GET). Release AH adds, after the fields it
    had, structure_text_data_version and structure_grants_lacking (structure_fields)."""
    ok, data_version, detail = db_check()
    if request.method == "HEAD":
        resp = HttpResponse(b"", status=200 if ok else 503, content_type="application/json")
    else:
        body = {"ok": ok, "version": code_version(), "data_version": data_version, "db": detail, "time": iso(time.time()),
                "text_data_version": text_version(), "patentref_version": patentref_version(), **structure_fields()}
        resp = JsonResponse(body, status=200 if ok else 503)
    resp["Cache-Control"] = "no-store"
    resp["X-Data-Version"] = data_version or "unversioned"
    return resp


# ---------------------------------------------------------------- figures


def pct(sorted_values, q):
    if not sorted_values:
        return None
    k = max(0, min(len(sorted_values) - 1, int(round(q * (len(sorted_values) - 1)))))
    return sorted_values[k]


OWN_KEY_SECONDS = 600  # how long a worker keeps the prefixes of the service's own keys before it reads the files again
_own_cache = {"at": 0.0, "prefixes": frozenset()}


def _own_key(entry):
    """The key one entry of the own-key list names, read here and returned only to own_key_prefixes(); None when the file
    is missing, unreadable or without the key. An entry is a path, whose first line is the key (the operator's and the
    probe's key files), or a (path, NAME) pair for an env file, whose NAME=value line holds it (an optional `export `, and
    quotes around the value, allowed). Nothing of the file is printed, logged or kept, and no error names its content."""
    if isinstance(entry, (list, tuple)):
        if len(entry) != 2 or not entry[0] or not entry[1]:
            return None
        path, name = str(entry[0]), str(entry[1])
    else:
        path, name = str(entry or ""), None
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            if name is None:
                return fh.readline().strip()
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):].lstrip()
                if line.startswith(name + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return None


def own_account_prefixes(domains):
    """Release AG: the key prefixes of the accounts on the operator's own email domains (settings.LAPSE_OWN_ACCOUNT_DOMAINS,
    his test keys): a key counts as his when its own email or its account's email ends in @ and one of the domains, the whole
    domain and any case (a subdomain or a longer name does not match). Read from the account database inside this process;
    no email, key or prefix is printed or logged. An empty set when the list is empty or the database cannot be read."""
    want = {str(d).strip().lower() for d in domains if str(d).strip()}
    if not want:
        return set()
    try:
        from django.db.models import Q

        from API.models import APIUserKey

        cond = Q()
        for d in want:
            cond |= Q(email__iendswith="@" + d) | Q(account__email__iendswith="@" + d)
        out = set()
        for prefix, e1, e2 in APIUserKey.objects.filter(cond).values_list("prefix", "email", "account__email"):
            if any(e and str(e).rsplit("@", 1)[-1].strip().lower() in want for e in (e1, e2)) and prefix:
                out.add(str(prefix)[:16])
        return out
    except Exception:  # noqa: BLE001 - the figures never fail on this list; those keys then count
        return set()


def own_named_prefixes(names):
    """Release AH: the key prefixes of every key named as one of the service's own tools names its key
    (settings.LAPSE_OWN_KEY_NAMES: lapse-local-test, the operator key lapse_tools/create_test_key.py mints, and uptime-probe,
    the GitHub probe's key, ops/monitoring.md), revoked keys included: a key minted anew under such a name is left out from
    the moment it is made, and the requests of the key it replaced stay out for as long as the request log keeps them. Read from
    the account database inside this process; no key or prefix is printed or logged. An empty set when the list is empty or
    the database cannot be read."""
    want = {str(n).strip() for n in names if str(n).strip()}
    if not want:
        return set()
    try:
        from API.models import APIUserKey

        return {str(p)[:16] for p in APIUserKey.objects.filter(name__in=sorted(want)).values_list("prefix", flat=True) if p}
    except Exception:  # noqa: BLE001 - the figures never fail on this list; those keys then count
        return set()


OWN_LIST_PREFIX = re.compile(r"[A-Za-z0-9]{6,16}")


def own_listed_prefixes(path):
    """Release AH: the key prefixes named by the operator's own list (settings.LAPSE_OWN_KEYS_LIST, /data/api/own_keys.txt on
    the box; no file, no entry), for his keys on an address of no own domain, such as a personal mailbox: one entry a line, an
    email address (every key whose own email or whose account's email is that address, any case) or a key prefix as the usage
    endpoint shows it; '#' starts a comment. The file holds no key: addresses and prefixes only. Read inside this process; no
    entry is printed or logged. An empty set when the file is missing or unreadable."""
    if not path:
        return set()
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return set()
    emails, out = set(), set()
    for line in lines:
        e = line.split("#", 1)[0].strip()
        if not e:
            continue
        if "@" in e:
            emails.add(e.lower())
        elif OWN_LIST_PREFIX.fullmatch(e):
            out.add(e[:16])
    if emails:
        try:
            from django.db.models import Q

            from API.models import APIUserKey

            cond = Q()
            for e in emails:
                cond |= Q(email__iexact=e) | Q(account__email__iexact=e)
            out |= {str(p)[:16] for p in APIUserKey.objects.filter(cond).values_list("prefix", flat=True) if p}
        except Exception:  # noqa: BLE001 - the figures never fail on this list; those keys then count
            pass
    return out


def own_key_prefixes():
    """The key prefixes of the service's own requests, left out of the status page's API figures and the structure
    layer's usage counter (lapse_accounts/usage_counts.py): the operator key in the file that LAPSE_API_KEY_FILE names in
    the API's environment (/data/api/test_api_key.txt on the box, ops/deploy.md), which the daily contract run, the
    deploy's live checks and the operator's test suites send, plus the entries of settings.LAPSE_OWN_KEY_EXTRA_FILES (on
    the box: the GitHub probe's key file and the beta test account's env file, pvapi/settings/lapse_local.py);
    settings.LAPSE_OWN_KEY_FILES, when set, replaces the whole list. The request log keeps a key's prefix (the part before
    the dot, the same characters the usage endpoint shows), so the prefix is what is compared; each key is read inside
    this process by _own_key() and not kept, and neither a key nor a prefix is printed or logged. A file that is missing
    or unreadable gives no prefix, and that key's requests then count. Release AG adds the keys of accounts on the operator's
    own email domains (own_account_prefixes); release AH the keys named as the service's own tools name theirs, revoked ones
    included (own_named_prefixes), and the operator's own list of addresses and prefixes (own_listed_prefixes). Release AO adds
    the prefix the request log gives the hosted MCP server's keyless answers (lapse_accounts/keyless_lane.py KEYLESS_PREFIX):
    they are not usage, so they are left out of the same figures and counted with the service's own requests."""
    now = time.time()
    with _lock:
        if now - _own_cache["at"] < OWN_KEY_SECONDS:
            return _own_cache["prefixes"]
    out = set()
    for got in own_key_rules().values():
        out |= got
    with _lock:
        _own_cache["at"], _own_cache["prefixes"] = now, frozenset(out)
    return _own_cache["prefixes"]


def own_key_rules():
    """{rule: the prefixes it names} for own_key_prefixes(), and for manage.py own_keys, which prints the counts only:
    files (the operator key and the entries of LAPSE_OWN_KEY_EXTRA_FILES, or LAPSE_OWN_KEY_FILES), domains
    (LAPSE_OWN_ACCOUNT_DOMAINS), names (LAPSE_OWN_KEY_NAMES), list (LAPSE_OWN_KEYS_LIST) and, from release AO, keyless (the
    hosted MCP server's keyless answers)."""
    files = getattr(settings, "LAPSE_OWN_KEY_FILES", None)
    if files is None:
        files = [f for f in (os.environ.get("LAPSE_API_KEY_FILE"),) if f] + list(getattr(settings, "LAPSE_OWN_KEY_EXTRA_FILES", None) or [])
    by_file = set()
    for entry in files:
        key = _own_key(entry)
        if key and "." in key:  # the form keys have here (prefix.secret); anything else is not compared
            by_file.add(key.split(".", 1)[0][:16])
    from lapse_accounts.keyless_lane import KEYLESS_PREFIX

    return {"files": by_file,
            "domains": own_account_prefixes(getattr(settings, "LAPSE_OWN_ACCOUNT_DOMAINS", None) or ()),
            "names": own_named_prefixes(getattr(settings, "LAPSE_OWN_KEY_NAMES", None) or ()),
            "list": own_listed_prefixes(getattr(settings, "LAPSE_OWN_KEYS_LIST", None) or ""),
            # release AO: the hosted MCP server's keyless answers (lapse_accounts/keyless_lane.py), left out like the above
            "keyless": {KEYLESS_PREFIX}}


def request_figures(path, since, api_prefix="/api/v1/", meta_prefix="/api/v1/meta/", own=None):
    """Counts and latency over request_log rows newer than `since` (epoch). API figures cover the data
    paths (under /api/v1/ but not /api/v1/meta/); the meta paths (sign-up, keys, usage, health, this page)
    and everything else (scanners asking for wp-admin, the root redirect) are counted apart so probes and
    noise do not pad the numbers.

    Two kinds of answer are not server errors here (independent audit 7, B22): a 501 on a route whose data set is
    documented as not served (API/lapse_errors.py DEFERRED_ROUTES) counts as not_served, and the service's own
    requests (the keys of own_key_prefixes(): the contract run, which asks for a few documented 500s on purpose, the
    deploy's checks, the operator's tests, the GitHub probe, the beta test account's drills) are left out of every API
    figure and counted as own_requests. So
    server_errors and the rates count the 5xx answers other clients got, other than the documented 501s."""
    from API.lapse_errors import is_deferred_route

    out = {"requests": 0, "meta_requests": 0, "other_requests": 0, "ok": 0, "client_errors": 0, "rejected": 0, "server_errors": 0,
           "not_served": 0, "admitted": 0, "p50_ms": None, "p95_ms": None, "max_ms": None, "error_rate": None,
           "server_error_rate": None, "own_requests": 0}
    if not path or not os.path.exists(path):
        return out
    own = sorted(own_key_prefixes() if own is None else own)
    base_where = "ts >= ? AND path LIKE ? AND path NOT LIKE ?"
    base_args = (since, api_prefix + "%", meta_prefix + "%")
    if own:
        marks = ",".join("?" * len(own))
        api_where = base_where + f" AND COALESCE(prefix, '') NOT IN ({marks})"
        own_where = base_where + f" AND prefix IN ({marks})"
    else:
        api_where, own_where = base_where, None
    api_args = base_args + tuple(own)
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='request_log'").fetchone():
            con.close()
            return out
        rows = con.execute(f"SELECT status, COUNT(*) FROM request_log WHERE {api_where} GROUP BY status", api_args).fetchall()
        deferred = sum(c for p, c in con.execute(f"SELECT path, COUNT(*) FROM request_log WHERE {api_where} AND status = 501 GROUP BY path",
                                                  api_args) if is_deferred_route(p, api_prefix))
        out["meta_requests"] = con.execute("SELECT COUNT(*) FROM request_log WHERE ts >= ? AND path LIKE ?", (since, meta_prefix + "%")).fetchone()[0]
        out["other_requests"] = con.execute("SELECT COUNT(*) FROM request_log WHERE ts >= ? AND path NOT LIKE ?", (since, api_prefix + "%")).fetchone()[0]
        if own_where:
            out["own_requests"] = con.execute(f"SELECT COUNT(*) FROM request_log WHERE {own_where}", api_args).fetchone()[0]
        total = sum(c for _, c in rows)
        out["requests"] = total
        for status, c in rows:
            if status >= 500:
                out["server_errors"] += c
            elif status in (403, 429):
                out["rejected"] += c
            elif status >= 400:
                out["client_errors"] += c
            else:
                out["ok"] += c
        out["server_errors"] -= deferred
        out["not_served"] = deferred
        if total:
            # latency over admitted requests (not the 403/429 refusals, which answer in microseconds)
            n = con.execute(f"SELECT COUNT(*) FROM request_log WHERE {api_where} AND status NOT IN (403, 429)", api_args).fetchone()[0]
            out["admitted"] = n
            if n:
                def nth(q):
                    k = max(0, min(n - 1, int(round(q * (n - 1)))))
                    return con.execute(f"SELECT ms FROM request_log WHERE {api_where} AND status NOT IN (403, 429) ORDER BY ms LIMIT 1 OFFSET ?",
                                       api_args + (k,)).fetchone()[0]
                out["p50_ms"] = round(nth(0.5), 1)
                out["p95_ms"] = round(nth(0.95), 1)
                out["max_ms"] = round(nth(1.0), 1)
            out["error_rate"] = round(100.0 * (out["client_errors"] + out["server_errors"]) / total, 3)
            out["server_error_rate"] = round(100.0 * out["server_errors"] / total, 3)
        con.close()
    except sqlite3.Error as exc:
        out["error"] = exc.__class__.__name__
    return out


def figures_30d(path, now):
    """request_figures() over the last 30 days, kept FIGURES_30D_SECONDS in this worker; an answer with an error is not kept.
    The 24-hour figures are read on every computation (a few milliseconds)."""
    with _lock:
        m = _figures_30d
        if m["data"] is not None and m["path"] == path and now - m["at"] < FIGURES_30D_SECONDS:
            return dict(m["data"])
    data = request_figures(path, now - 30 * 86400)
    if "error" not in data:
        with _lock:
            m["at"], m["path"], m["data"] = now, path, dict(data)
    return data


def uptime_figures(history_path, now=None):
    """The 5.8 running figure from the mirrored probe history."""
    now = now or time.time()
    start = parse_iso(UPTIME_CLOCK_START)
    out = {"clock_start": UPTIME_CLOCK_START, "cadence_minutes": PROBE_CADENCE_MIN, "schedule_note": PROBE_SCHEDULE_NOTE,
           "elapsed_minutes": int((now - start) / 60),
           "down_minutes": 0.0, "uptime_percent": None, "probes": 0, "failed_probes": 0, "probes_24h": 0, "failed_24h": 0,
           "last_probe": None, "mirror_age_minutes": None, "outages": [], "source": history_path, "note": ""}
    if not os.path.exists(history_path):
        out["note"] = "no probe history mirrored yet"
        return out
    try:
        out["mirror_age_minutes"] = int((now - os.path.getmtime(history_path)) / 60)
        hist = json.loads(Path(history_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        out["note"] = f"history unreadable: {exc.__class__.__name__}"
        return out
    probes = [p for p in hist.get("probes", []) if isinstance(p, dict) and parse_iso(p.get("t", "")) is not None]
    probes.sort(key=lambda p: parse_iso(p["t"]))
    probes = [p for p in probes if parse_iso(p["t"]) >= start]
    out["probes"] = len(probes)
    out["failed_probes"] = sum(1 for p in probes if not p.get("ok"))
    if probes:
        # the probe began after the clock: the minutes before the first probe are unobserved and counted as up
        out["measured_since"] = probes[0]["t"]
        out["unobserved_minutes"] = int((parse_iso(probes[0]["t"]) - start) / 60)
    day_ago = now - 86400
    out["probes_24h"] = sum(1 for p in probes if parse_iso(p["t"]) >= day_ago)
    out["failed_24h"] = sum(1 for p in probes if parse_iso(p["t"]) >= day_ago and not p.get("ok"))
    down = 0.0
    outages = []
    prev = None
    cur = None
    for p in probes:
        t = parse_iso(p["t"])
        if not p.get("ok") and prev is not None and not prev.get("ok"):
            span = min((t - parse_iso(prev["t"])) / 60.0, MAX_DOWN_SPAN_MIN)
            down += span
            if cur is None:
                cur = {"from": prev["t"], "to": p["t"], "minutes": span}
            else:
                cur["to"] = p["t"]
                cur["minutes"] += span
        elif p.get("ok") and cur is not None:
            cur["minutes"] = round(cur["minutes"], 1)
            outages.append(cur)
            cur = None
        prev = p
    if cur is not None:
        cur["minutes"] = round(cur["minutes"], 1)
        cur["open"] = True
        outages.append(cur)
    out["down_minutes"] = round(down, 1)
    if out["elapsed_minutes"] > 0:
        out["uptime_percent"] = round(100.0 * (1 - down / out["elapsed_minutes"]), 4)
    # the same rule on the probes up to the observer switch only (a span that crosses it counts up to it)
    switch = parse_iso(OBSERVER_SWITCH)
    before, prev = 0.0, None
    for p in probes:
        t = parse_iso(p["t"])
        if prev is not None and parse_iso(prev["t"]) >= switch:
            break
        if not p.get("ok") and prev is not None and not prev.get("ok"):
            before += min((min(t, switch) - parse_iso(prev["t"])) / 60.0, MAX_DOWN_SPAN_MIN)
        prev = p
    out["down_minutes_before_switch"] = round(before, 1)
    out["outages"] = outages[-10:]
    if probes:
        last = probes[-1]
        out["last_probe"] = {"t": last.get("t"), "ok": bool(last.get("ok")), "status": last.get("status"), "ms": last.get("ms"),
                             "keyed": last.get("keyed"), "data_version": last.get("data_version"), "runner": last.get("runner")}
        out["last_probe_age_minutes"] = int((now - parse_iso(last["t"])) / 60)
    return out


def _iso_seconds(s):
    t = parse_iso(s) if isinstance(s, str) else None
    return iso(t) if t is not None else None


def external_check_figures(path, now=None):
    """The UptimeRobot check of the health route, from the mirror the watchdog writes (patentref
    ops/uptime/uptimerobot.py; GET calls with a read-only key, at most one a minute), with the incident ledger the
    mirror keeps. Since 2026-10-15 UptimeRobot is the official observer of the 5.8 figure from OBSERVER_SWITCH on
    (official_uptime); the GitHub probe history counts before it."""
    now = now or time.time()
    out = {"provider": "UptimeRobot", "configured": False, "state": None, "state_since": None, "last_check_at": None,
           "last_check_age_minutes": None, "last_check_ms": None, "interval_minutes": None, "checks_24h": None, "regions": [],
           "last_incident": None, "incidents": [], "read_at": None, "read_age_minutes": None, "fresh": False, "note": ""}
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        out["note"] = "not set up yet"
        return out
    except (OSError, ValueError):
        out["note"] = "reading unavailable"
        return out
    if not isinstance(doc, dict):
        out["note"] = "reading unavailable"
        return out
    out["configured"] = True
    for row in doc.get("incidents") or []:
        if isinstance(row, dict) and parse_iso(row.get("started_at") or "") is not None:
            d = row.get("duration_s")
            out["incidents"].append({"started_at": _iso_seconds(row["started_at"]), "duration_s": d if isinstance(d, (int, float)) else None,
                                     "status": (row.get("status") or "").lower() or None, "reason": row.get("reason")})
    t = parse_iso(doc.get("last_ok_at") or "")
    if t is not None:
        out["read_at"] = iso(t)
        out["read_age_minutes"] = int((now - t) / 60)
        out["fresh"] = (now - t) <= EXTERNAL_FRESH_MIN * 60
    if not doc.get("fetch_ok"):
        out["note"] = "the last read of the UptimeRobot record failed"
    m = doc.get("monitor") if isinstance(doc.get("monitor"), dict) else None
    if not m:
        out["note"] = out["note"] or "no reading yet"
        return out
    out["state"] = m.get("state")
    out["state_since"] = _iso_seconds(m.get("state_since"))
    out["last_check_at"] = _iso_seconds(m.get("last_check_at"))
    lt = parse_iso(out["last_check_at"] or "")
    if lt is not None:
        out["last_check_age_minutes"] = int((now - lt) / 60)
    if isinstance(m.get("last_check_ms"), (int, float)):
        out["last_check_ms"] = m["last_check_ms"]
    iv = m.get("interval_s")
    if isinstance(iv, (int, float)) and iv > 0:
        out["interval_minutes"] = int(iv // 60) if iv % 60 == 0 else round(iv / 60.0, 1)
    if isinstance(m.get("checks_24h"), int):
        out["checks_24h"] = m["checks_24h"]
    out["regions"] = [r for r in (m.get("regions") or []) if isinstance(r, str)]
    inc = m.get("last_incident")
    if isinstance(inc, dict):
        out["last_incident"] = {"started_at": _iso_seconds(inc.get("started_at")), "duration_s": inc.get("duration_s"),
                                "reason": inc.get("reason"), "status": (inc.get("status") or "").lower() or None}
    return out


def keyed_check_figures(path, now=None):
    """Release AM (PatentRef 1.30.0): the keyed check the box runs on a timer of its own every KEYED_CADENCE_MIN minutes (patentref
    ops/systemd/keyed_check.py on patentref-keyed-check.timer: one keyed query of the public API at https://patentref.io, as a
    client sends it, with the operator key read inside that process and never written), from the file the job writes: its last run
    (time, pass or fail, the HTTP status, how long the answer took, the data version it named, an error's class name) and its
    runs of the last 24 hours. A last run older than KEYED_FRESH_MIN minutes is stale. No path, key or host of the box is in the
    answer; a value of the file that is not of its kind is left out."""
    now = now or time.time()
    out = {"source": "a timer on the box", "cadence_minutes": KEYED_CADENCE_MIN, "configured": False, "query": None, "last_run": None,
           "last_run_age_minutes": None, "fresh": False, "runs_24h": 0, "failed_24h": 0, "note": ""}
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        out["note"] = "no run yet"
        return out
    except (OSError, ValueError):
        out["note"] = "reading unavailable"
        return out
    if not isinstance(doc, dict):
        out["note"] = "reading unavailable"
        return out
    out["configured"] = True
    q = doc.get("query")
    if isinstance(q, str) and q.startswith("GET /api/v1/") and len(q) <= 200 and "\n" not in q:
        out["query"] = q
    runs = []
    for r in doc.get("runs") or []:
        t = parse_iso(r["t"]) if isinstance(r, dict) and isinstance(r.get("t"), str) else None
        if t is not None and t <= now + 60:
            runs.append((t, r))
    runs.sort(key=lambda x: x[0])
    day = [r for t, r in runs if t >= now - 86400]
    out["runs_24h"] = len(day)
    out["failed_24h"] = sum(1 for r in day if r.get("ok") is not True)
    if not runs:
        out["note"] = "no run yet"
        return out
    t, last = runs[-1]
    st, ms, dv, err = last.get("status"), last.get("ms"), last.get("data_version"), last.get("error")
    out["last_run"] = {
        "t": iso(t), "ok": last.get("ok") is True,
        "status": st if isinstance(st, int) and not isinstance(st, bool) and 100 <= st <= 599 else None,
        "ms": round(float(ms), 1) if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms == ms and 0 <= ms < 1e7 else None,
        "data_version": dv if isinstance(dv, str) and re.fullmatch(r"[0-9A-Za-z._-]{1,40}", dv) else None,
        "error": err if isinstance(err, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.]{0,59}", err) else None}
    out["last_run_age_minutes"] = max(0, int((now - t) / 60))
    out["fresh"] = (now - t) <= KEYED_FRESH_MIN * 60
    return out


def official_uptime(up, ext, now=None):
    """The 5.8 figure by the rule of 2026-10-15 (decisions.md; patentref ops/monitoring.md section 4): from the clock
    start to OBSERVER_SWITCH the GitHub probe rule (uptime_figures), from the switch on UptimeRobot's incidents as the
    box's mirror recorded them (an incident still open counts up to now while the reading is fresh, else up to the last
    read). Until the box holds a reading of UptimeRobot's record, the GitHub rule counts after the switch too, and the
    note says so."""
    now = now or time.time()
    start, switch = parse_iso(UPTIME_CLOCK_START), parse_iso(OBSERVER_SWITCH)
    out = {"clock_start": UPTIME_CLOCK_START, "switch_at": OBSERVER_SWITCH, "observer_before": "GitHub probe",
           "observer_after": "UptimeRobot", "elapsed_minutes": int((now - start) / 60), "down_minutes": None,
           "down_minutes_before_switch": up.get("down_minutes_before_switch", 0.0), "down_minutes_after_switch": None,
           "uptime_percent": None, "incidents_after_switch": [], "read_at": ext.get("read_at"), "note": ""}
    read = parse_iso(ext.get("read_at") or "")
    if not ext.get("configured") or read is None or now < switch:
        out["observer_after"] = "GitHub probe"
        out["down_minutes"] = up.get("down_minutes", 0.0)
        out["down_minutes_after_switch"] = round(out["down_minutes"] - out["down_minutes_before_switch"], 1)
        if now >= switch:
            out["note"] = "UptimeRobot's record is not on the box yet; the GitHub probe counts until it is."
    else:
        after, rows = 0.0, []
        for inc in ext.get("incidents") or []:
            t0 = parse_iso(inc.get("started_at") or "")
            if t0 is None or t0 < switch:
                continue
            d = inc.get("duration_s") if isinstance(inc.get("duration_s"), (int, float)) else 0
            if inc.get("status") != "resolved":
                end = now if ext.get("fresh") else read
                d = max(d, end - t0)
            after += d / 60.0
            rows.append({"started_at": inc.get("started_at"), "minutes": round(d / 60.0, 1), "status": inc.get("status"), "reason": inc.get("reason")})
        out["down_minutes_after_switch"] = round(after, 1)
        out["down_minutes"] = round(out["down_minutes_before_switch"] + after, 1)
        out["incidents_after_switch"] = rows[-10:]
        if not ext.get("fresh"):
            out["note"] = f"UptimeRobot's record was last read {ext.get('read_age_minutes')} minutes ago; the minutes since then are not observed yet."
    if out["elapsed_minutes"] > 0:
        out["uptime_percent"] = round(100.0 * (1 - out["down_minutes"] / out["elapsed_minutes"]), 4)
    return out


def refresh_figures(p):
    out = {"last_check": None, "current": None, "next": None}
    try:
        logs = sorted(Path(p["refresh_logs"]).glob("refresh_check_*.txt"))
        if logs:
            last = logs[-1]
            lines = last.read_text(encoding="utf-8", errors="replace").splitlines()
            rc = None
            for line in reversed(lines):
                if line.startswith("exit "):
                    rc = int(line.split()[1])
                    break
            stamp = last.stem.replace("refresh_check_", "")
            t = datetime.strptime(stamp, "%Y%m%d_%H%M%S").replace(tzinfo=timezone.utc)
            verdict = {0: "nothing new", 10: "new data, build started", None: "no exit line"}.get(rc, f"error (exit {rc})")
            out["last_check"] = {"t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "exit": rc, "verdict": verdict,
                                 "products": [ln.split()[0] for ln in lines if ln and not ln.startswith("exit ") and len(ln.split()) > 2][:8]}
    except (OSError, ValueError):
        pass
    for key, name in (("current", "current_sidecar"), ("next", "next_sidecar")):
        try:
            if os.path.exists(p[name]):
                d = json.loads(Path(p[name]).read_text(encoding="utf-8"))
                gates = d.get("gates", {})
                out[key] = {"data_version": d.get("data_version"), "verdict": d.get("verdict"), "built_at": d.get("built_at"),
                            "swapped": bool(d.get("swapped")), "swapped_at": d.get("swapped_at"),
                            "gates": {g: x.get("status") for g, x in gates.items() if isinstance(x, dict)}}
        except (OSError, ValueError):
            out[key] = {"error": "sidecar unreadable"}
    return out


def box_figures(p):
    out = {"disks": [], "memory": None, "load": None, "backup": None, "watchdog": None}
    for mount in p["disks"]:
        try:
            u = shutil.disk_usage(mount)
            out["disks"].append({"mount": mount, "free_gb": round(u.free / 1e9, 1), "total_gb": round(u.total / 1e9, 1),
                                 "free_percent": round(100.0 * u.free / u.total, 1)})
        except OSError:
            out["disks"].append({"mount": mount, "error": "unreadable"})
    try:
        mem = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            mem[k] = int(v.split()[0])
        out["memory"] = {"available_gb": round(mem["MemAvailable"] / 1e6, 1), "total_gb": round(mem["MemTotal"] / 1e6, 1),
                         "available_percent": round(100.0 * mem["MemAvailable"] / mem["MemTotal"], 1)}
    except (OSError, KeyError, ValueError):
        pass
    try:
        out["load"] = [round(x, 2) for x in os.getloadavg()]
        out["cpus"] = os.cpu_count()
    except OSError:
        pass
    try:
        lines = Path(p["backup_journal"]).read_text(encoding="utf-8").splitlines()
        if lines:
            j = json.loads(lines[-1])
            out["backup"] = {"t": j.get("time"), "ok": bool(j.get("ok")), "drive": j.get("drive"), "storage_box": j.get("storage_box"),
                             "seconds": j.get("seconds")}
    except (OSError, ValueError):
        pass
    try:
        if os.path.exists(p["watchdog_state"]):
            w = json.loads(Path(p["watchdog_state"]).read_text(encoding="utf-8"))
            out["watchdog"] = {"t": w.get("last_run"), "checks": w.get("checks", {})}
    except (OSError, ValueError):
        pass
    return out


def alert_figures(path, days=7):
    """The newest line per check from alerts.jsonl in the last `days`; open means the newest line is a breach."""
    latest = {}
    try:
        cutoff = time.time() - days * 86400
        for line in Path(path).read_text(encoding="utf-8").splitlines()[-2000:]:
            try:
                a = json.loads(line)
            except ValueError:
                continue
            t = parse_iso(a.get("time", ""))
            if t is None or t < cutoff:
                continue
            latest[a.get("check", "?")] = a
    except OSError:
        return {"open": [], "recent": []}
    items = sorted(latest.values(), key=lambda a: a.get("time", ""), reverse=True)
    return {"open": [a for a in items if a.get("state") == "breach"], "recent": items[:20]}


def collect():
    p = paths()
    now = time.time()
    ok, data_version, detail = db_check()
    data = {
        "generated_at": iso(now),
        "cache_seconds": CACHE_SECONDS,
        "service": {"name": "PatentRef API", "base": "https://patentref.io/api/v1/", "health": ok, "health_detail": detail,
                    "code_version": code_version(), "data_version": data_version},
        "uptime": uptime_figures(p["probe_history"], now),
        "external_check": external_check_figures(p["uptimerobot"], now),
        "keyed_check": keyed_check_figures(p["keyed_check"], now),   # release AM
        "uptime_official": None,
        "requests_24h": request_figures(p["request_log"], now - 86400),
        "requests_30d": figures_30d(p["request_log"], now),
        "refresh": refresh_figures(p),
        "box": box_figures(p),
        "alerts": alert_figures(p["alerts"]),
    }
    up = data["uptime"]
    ext = data["external_check"]
    data["uptime_official"] = official_uptime(up, ext, now)
    if not ok:
        data["state"] = ("down", "The API is not answering health checks on the box.")
    elif up.get("outages") and up["outages"][-1].get("open"):
        data["state"] = ("down", "The last two external probes failed.")
    elif ext.get("fresh") and ext.get("state") == "down":
        data["state"] = ("degraded", "UptimeRobot reports the API down from its network; the box itself answers.")
    elif service_alerts(data["alerts"]["open"]):
        data["state"] = ("degraded", ALERTS_SENTENCE.format(n=len(service_alerts(data["alerts"]["open"]))))
    elif up.get("last_probe") and not up["last_probe"]["ok"]:
        data["state"] = ("degraded", "The last external probe failed; one more failure counts as down.")
    else:
        data["state"] = ("ok", "All checks passing.")
    return data


PUBLIC_PROBE_SOURCE = "https://github.com/patentref/status"
PUBLIC_DISK_NAMES = {"/": ("system", "disk_root"), "/data": ("data", "disk_data")}
PUBLIC_CHECK_KEYS = ("ok", "fails", "checked", "breach_since", "last_alert")
# Release AS: the watchdog's checks that watch the people using the service rather than the service itself (key_burst: many keys
# asked for from one email domain or address). Their alerts reach the operator's desk; they never put the status page at
# degraded, and the public figures leave them out.
OPERATOR_ONLY_CHECKS = frozenset({"key_burst"})


def service_alerts(lines):
    return [a for a in lines if a.get("check") not in OPERATOR_ONLY_CHECKS]


def public_view(data):
    """The figures a keyless reader gets from status.json and the status page: no server paths, no desk ids,
    no disk or memory sizes, no host names, no load figures. Disks and memory keep the free share and whether
    the watchdog's threshold holds; watchdog checks keep their state and times without the detail text (it
    carries sizes and paths); alert lines keep the check, the state and the time. collect() keeps the full
    figures for tools on the box (the watchdog reads its own state file, not this view)."""
    d = copy.deepcopy(data)
    u = d.get("uptime") or {}
    if "source" in u:
        u["source"] = PUBLIC_PROBE_SOURCE
    box = d.get("box") or {}
    checks = (box.get("watchdog") or {}).get("checks") or {}
    disks = []
    for i, disk in enumerate(box.get("disks") or []):
        name, check = PUBLIC_DISK_NAMES.get(disk.get("mount"), (f"disk {i + 1}", ""))
        row = {"name": name, "free_percent": disk.get("free_percent"), "ok": (checks.get(check) or {}).get("ok")}
        if disk.get("error"):
            row["error"] = "unreadable"
        disks.append(row)
    mem = box.get("memory")
    public_box = {
        "disks": disks,
        "memory": {"available_percent": mem.get("available_percent"), "ok": (checks.get("memory") or {}).get("ok")} if mem else None,
        "backup": box.get("backup"),
        "watchdog": None,
    }
    if box.get("watchdog"):
        public_box["watchdog"] = {"t": box["watchdog"].get("t"),
                                  "checks": {name: {k: c.get(k) for k in PUBLIC_CHECK_KEYS} for name, c in checks.items()
                                             if isinstance(c, dict) and name not in OPERATOR_ONLY_CHECKS}}
    d["box"] = public_box
    alerts = d.get("alerts") or {}
    d["alerts"] = {k: [{"time": a.get("time"), "check": a.get("check"), "state": a.get("state")} for a in service_alerts(alerts.get(k, []))]
                   for k in ("open", "recent")}
    return d


def _servable(box):
    """The answer box holds while it is under STALE_SECONDS old, else None. Called with _lock held."""
    if box["data"] is not None and time.time() - box["at"] < STALE_SECONDS:
        return box["data"]
    return None


def cached():
    """The answer this worker holds while it is under CACHE_SECONDS old. Past that, the request that finds it old takes the
    busy flag and computes the next answer (collect()) in its own thread, and the worker's other requests get the answer
    held while it runs; no thread is started. A flag held over BUSY_SECONDS is taken over by the next request. A failed
    computation leaves the answer held, and its error class is logged once until a computation succeeds again. An answer
    STALE_SECONDS old is never served: a request with nothing younger to serve waits up to WAIT_SECONDS for the computation
    another request runs (a worker's first answer, after a reload), and otherwise gets None, which the views answer 503."""
    now = time.time()
    with _lock:
        box = _cache
        if box["data"] is not None and now - box["at"] < CACHE_SECONDS:
            return box["data"]
        busy = box.get("busy")
        if busy is not None and now - busy[0] < BUSY_SECONDS:  # another request of this worker computes the next answer
            held = _servable(box)
            if held is not None:
                return held
            _computed.wait_for(lambda: box.get("busy") is not busy, WAIT_SECONDS)
            return _servable(box)
        token = box["busy"] = (now, object())
    if busy is not None:
        log.warning("status figures: a computation held the flag over %d s; the next one runs in this request", BUSY_SECONDS)
    try:
        data = collect()
    except Exception as exc:  # noqa: BLE001 - the answer held stays; the class name is logged once, no internals
        with _lock:
            if box.get("busy") is token:
                box["busy"] = None
            first = box.get("failed") is None
            box["failed"] = exc.__class__.__name__
            _computed.notify_all()
            held = _servable(box)
        if first:
            log.warning("status figures not computed (%s); the answer held is served while under %d minutes old",
                        exc.__class__.__name__, STALE_SECONDS // 60)
        return held
    with _lock:
        if box["data"] is None or box["at"] <= now:  # a computation taken over that ends late keeps the newer answer
            box["at"], box["data"] = now, data
        if box.get("busy") is token:
            box["busy"] = None
        box["failed"] = None
        _computed.notify_all()
        return _servable(box)


def _as_of(data_version):
    """The page header's as-of date: the as_of of GET /api/v1/meta/ for the build in service (public.build_as_of), as on
    every page of the site (release AD; until then the served file's modification day, a day after the as-of date)."""
    try:
        return public.build_as_of(data_version) or ""
    except Exception:  # noqa: BLE001 - the status page never fails on its header's date
        return ""


UNAVAILABLE_HTML = ('<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
                    '<meta name="viewport" content="width=device-width, initial-scale=1"><title>Status | PatentRef</title></head>\n'
                    '<body><main><h1>Status temporarily unavailable</h1><p>The status figures cannot be computed at the moment. '
                    'Try again in a minute; <a href="/api/v1/meta/health/">/api/v1/meta/health/</a> answers whether the API is up.'
                    '</p></main></body></html>\n')


def unavailable(as_json):
    """503 when the worker has no answer under STALE_SECONDS old to serve (cached() gave None): an old answer is never
    shown as current, and this answer is not kept by any cache."""
    if as_json:
        resp = JsonResponse({"error": UNAVAILABLE}, status=503)
        resp["Access-Control-Allow-Origin"] = "*"
    else:
        resp = HttpResponse(UNAVAILABLE_HTML, status=503, content_type="text/html; charset=utf-8")
    resp["Cache-Control"] = "no-store"
    return resp


@require_GET
def status_json(request):
    data = cached()
    if data is None:
        return unavailable(True)
    data = public_view(data)
    resp = JsonResponse(data, json_dumps_params={"indent": 1})
    resp["Cache-Control"] = f"public, max-age={CACHE_SECONDS}"
    resp["Access-Control-Allow-Origin"] = "*"
    return resp


# Plain words for the build checks on the HTML page (independent audit 3 of 2026-10-12, B4). status.json keeps the keys:
# they are stable field names, documented in llms-full.txt. A check this table does not name shows its key with spaces.
BUILD_CHECK_LABELS = {
    "fetch": "USPTO files fetched",
    "tripwire": "file formats unchanged",
    "build": "database built",
    "integrity": "database integrity",
    "count_deltas": "row counts against the previous build",
    "contract_examples": "the PatentsView API's example queries",
    "backtest_gate": "history-match score tested on past patents",
    "expiry_audit": "expiry audit of known patents",
}


def build_check_labels(gates):
    """[(plain label, state)] for the build checks of a refresh object, in its order."""
    return [(BUILD_CHECK_LABELS.get(k, str(k).replace("_", " ")), v) for k, v in (gates or {}).items()]


# Plain words for the watchdog's checks on the HTML page (release AD, PatentRef 1.22.0: the page showed "Degraded" and "1
# alert(s) open on the box" beside 100 percent uptime and did not say what the alert was). Each label says what its check
# watches, after the watchdog's table in ops/monitoring.md of the patentref repo. status.json keeps the check names and its
# state pair as they were: they are stable fields. A check this table does not name shows its name with spaces.
ALERT_LABELS = {
    "api_local": "the API's health answer on the box",
    "api_public": "the API's health answer at https://patentref.io",
    "api_unit": "the API's service on the box",
    "disk_root": "free space on the system disk",
    "disk_data": "free space on the data disk",
    "memory": "available memory on the box",
    "refresh_units": "a scheduled job of the box in a failed state, such as a data refresh step, the backup or a nightly check",
    "refresh_build": "a data refresh build running for more than 8 hours",
    "backup": "the nightly backup: not ok, or more than 27 hours old",
    "probe_mirror": "the copy of the GitHub probe history on the box: not fetched for 30 minutes",
    "registry_api": "the registry's API on the box",
    "registry_db": "the registry's database",
    "registry_keys": "the registry's signing keys",
    "uptimerobot": "UptimeRobot's record of the API: it reports the API down, or could not be read for 30 minutes",
}


def alert_label(check):
    return ALERT_LABELS.get(check) or str(check or "").replace("_", " ")


def _minute(t):
    """2026-11-05T10:15:00Z as 2026-11-05 10:15 UTC; anything else as it is."""
    t = str(t or "")
    return f"{t[:10]} {t[11:16]} UTC" if len(t) >= 16 and t[10] == "T" else t


def page_state(data):
    """The HTML page's state line, (class, heading, sentence); status.json keeps its state pair as it was. When open alerts
    of the box's watchdog are the only reason for "degraded" (the API answers its health check on the box, and neither the
    external probes nor UptimeRobot report it down), the heading says the API is up and how many alerts are open; in every
    state the sentence names each open alert in plain words, with its check and since when."""
    state, text = data["state"]
    alerts = (data.get("alerts") or {}).get("open") or []
    named = "; ".join(f"{alert_label(a.get('check'))} ({a.get('check')}, since {_minute(a.get('time'))})" for a in alerts)
    n = len(alerts)
    if state == "degraded" and n and text == ALERTS_SENTENCE.format(n=n):
        ext = data.get("external_check") or {}
        seen = " and UptimeRobot reports it up" if ext.get("fresh") and ext.get("state") == "up" else ""
        return state, f"API up, {n} alert{'' if n == 1 else 's'} open on the box", \
            f"The API answers its health check on the box{seen}. Open on the box: {named}."
    heading = {"ok": "Operational", "degraded": "Degraded"}.get(state, "Down")
    return state, heading, text + (f" Open on the box: {named}." if n else "")


def _coming():
    """Legal documents posted ahead of their effective date (the notice the Privacy Policy promises on this page)."""
    from lapse_accounts import legal

    try:
        return legal.upcoming()
    except Exception:  # noqa: BLE001 - the notice never takes the status page down
        return []


@require_GET
def status_page(request):
    if request.GET.get("format") == "json":
        return status_json(request)
    data = cached()
    if data is None:
        return unavailable(False)
    data = public_view(data)
    state, heading, sentence = page_state(data)
    html = render_to_string("lapse_accounts/status.html", {
        "d": data, "state": state, "state_heading": heading, "state_text": sentence,
        "alert_rows": [dict(a, label=alert_label(a.get("check"))) for a in (data.get("alerts") or {}).get("open") or []],
        "data_version": data["service"]["data_version"] or "unversioned", "as_of": _as_of(data["service"]["data_version"]),
        "json_url": "/api/v1/meta/status.json",
        "build_checks": build_check_labels(((data.get("refresh") or {}).get("current") or {}).get("gates")),
        "footer_lines": public.footer_lines(),
        "coming": _coming(),
    })
    resp = HttpResponse(html, content_type="text/html; charset=utf-8")
    resp["Cache-Control"] = f"public, max-age={CACHE_SECONDS}"
    return resp
