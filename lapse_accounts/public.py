"""Agent plumbing at the site root and the build facts endpoint (PatentRef gate 2.11).

  GET /llms.txt, /llms-full.txt, /openapi.json, /changes.txt, /LICENSES.md (and HEAD, release AJ: the same answer without its body)
      Static files served from the patentref repo clone on the box (LAPSE_PUBLIC_DIR, default
      /srv/lapse/public, and LAPSE_LICENSES_PATH, default /srv/lapse/LICENSES.md). The source of
      truth is that repo (public/ and tools/gen_openapi.py); this app only serves the files, so no
      Caddy change and no second copy. 404 when a file is absent. No key needed.
  GET /docs/errors/ and /docs/errors/<CODE>
      The RFC 9457 problem "type" targets: one plain-text explanation per X-Status-Reason-Code. A browser (an Accept
      header that prefers text/html) gets the same text as a page with a language, a title and a heading (checklist 7.6);
      every other client gets the plain text byte for byte.
  GET /api/v1/meta/
      Build facts of the snapshot in service: data_version (one per build), as_of (the newest
      release date among the build inputs), refreshed_at (when the build went into service),
      built_at, snapshot_sha256, previous_version, superseded_versions, the table delta the build
      recorded (counts current against next) and the fee value delta, the rules dataset version
      (rules_version), attribution and the license register URL. Read from the served file's
      _lapse_build rows and the runner's sidecars (/data/api/snapshot_current.json,
      /data/lapse/refresh_versions.json). No key needed. Cache-Control: no-cache (META_CACHE below):
      data_version is the X-Data-Version every answer of the API carries, read from the same file.

The page footers of the sign-up and status pages are generated from LICENSES.md (checklist 1.11):
`footer_lines()` returns the lines of its "Attribution lines" section ("## 5. Attribution lines" in the
register; the number is optional), with a fixed fallback when the
file is not on the box, so the attribution shown is always the register's.
"""
import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET, require_safe

PUBLIC_FILES = {
    "llms.txt": "text/plain; charset=utf-8",
    "llms-full.txt": "text/plain; charset=utf-8",
    "openapi.json": "application/json",
    "changes.txt": "text/plain; charset=utf-8",  # the public change list with the openapi.json info.version of each change
}
LICENSES_NAME = "LICENSES.md"
CACHE = "public, max-age=300"
FALLBACK_FOOTER = ["Patent data from PatentsView and the USPTO, used under CC BY 4.0. PatentRef is an independent service and is not affiliated with the USPTO."]

ERROR_CODES = {
    "ERR_Q": "400 Bad Request. The q, f, s or o parameter is invalid: malformed JSON in q, f, s or o; no q on a list endpoint other than the "
             "lookup endpoints (the cpc, uspc, ipc and wipo lists); more than one top-level key in q; an unknown field; a field outside the endpoint; "
             "a sort on a text field without a keyword form; q or s on the lapse group (it is returned with f only); 'offset' in o; a query over "
             "the cost cap (100 units, 64 criteria, depth 8); q over 16 KB (16,384 bytes) in a POST body; an operator inside a field "
             "({\"patent_title\":{\"_text_any\":\"pool\"}} where {\"_text_any\":{\"patent_title\":\"pool\"}} is meant) or given a plain value; "
             "_begins or _contains on a numeric, date or boolean field (for these three the X-Status-Reason header shows the shape to "
             "send; upstream answered them 500 ERR_ES). The cost cap also refuses _contains, a range or an "
             "empty _begins on a long-text field (claim_text, summary_text, description_text, draw_desc_text) without patent_id in the same _and: "
             "no index serves them, so they would read the whole table; use _text_any, _text_all or _text_phrase there. The X-Status-Reason "
             "header carries the upstream text. Two size limits answer before the API and carry no X-Status-Reason-Code: a request body over "
             "64,000 bytes answers 413 with an empty body, and a GET whose request line (the method, the path with its query string and the "
             "protocol) is over 8,190 bytes answers 400 with an HTML page, so a large q goes in a POST body.",
    "ERR_KEY": "403 Forbidden. No X-Api-Key header, or the key is unknown or revoked. Get a Free key at /api/v1/meta/signup/. "
               "On POST /api/v1/meta/keys/ it also answers an account whose key PatentRef revoked: such an account gets no new key "
               "(write to hello@patentref.io). "
               "A data endpoint answers the upstream body {\"detail\": \"You do not have permission to perform this action.\"} with no "
               "X-Status-Reason-Code header; the code appears as that header only on the account endpoints, and in the problem details body.",
    "ERR_ES": "500 Internal Server Error. The search backend raised an error or a timeout (20 s a statement, 30 s a request). "
              "On /api/v1/structure/claims/<patent_id>/ also a patent whose claims are over that endpoint's work cap (1,000 claim "
              "rows, 1,000,000 characters, 5 s a read), and on /api/v1/structure/brief/<patent_id>/ and "
              "/api/v1/structure/counts/<patent_id>/, which share it; no patent of the data in service is near it. The S1-D endpoints "
              "(experimental) share that cap and answer it too for a read of the long-text file over 5 s or a lookup in the "
              "structure file over 20 s.",
    "ERR_NOT_IMPLEMENTED": "501 Not Implemented. The endpoint's data set is not in this snapshot: pre-grant publications are deferred "
                           "to a later build, the NBER routes are dead upstream, the long-text endpoints answer it only when no "
                           "long-text file is in service (GET /api/v1/meta/health/ shows text_data_version), and any other endpoint answers it "
                           "while the build in service does not carry its data set. GET /api/v1/meta/ lists the data sets the build lacks under "
                           "deferred. The X-Status-Reason header names the data set and, where there is one, where the same facts are served "
                           "(the classifications come with each patent on /api/v1/patent/). A 501 does not count toward the monthly allowance.",
    "ERR_NO_STRUCTURE_FILE": "501 Not Implemented. The S1-D structure file (experimental) is not attached on this server: "
                             "GET /api/v1/structure/relations/<patent_id>/?rel=names_same_part and the units query (GET or POST "
                             "/api/v1/structure/units/) read it and answer this code while it is missing; the units of one patent "
                             "(/api/v1/structure/units/<patent_id>/), rel=recites, rel=states and /api/v1/structure/locate/ need "
                             "only the long-text file. A 501 does not count toward the monthly allowance.",
    "ERR_AUTH": "401 Unauthorized. The account endpoints need Authorization: Bearer <Supabase access token>; the token is missing, expired or not from the PatentRef project. "
                "On POST /api/v1/meta/keys/ a new account's key also needs its email address confirmed (403 until the link in the "
                "sign-up mail is opened) and an email domain that is not a throwaway one (403); when the sign-in service does not "
                "answer, the key waits (503 with Retry-After).",
    "ERR_SIGNUP_LIMIT": "429 Too Many Requests. More new accounts than allowed from one email domain (20 a day; 40 in 30 days unless "
                        "the domain is a public mail service) or from one network address (3 a day), or more keys minted or rotated "
                        "by one account in a day (10); try after the Retry-After seconds.",
    "ERR_TERMS": "403 Forbidden. POST /api/v1/meta/keys/ mints or rotates a key only once the PatentRef Terms of Service, Privacy Policy "
                 "and Acceptable Use Policy are accepted (https://patentref.io/docs/legal/terms, /docs/legal/privacy, /docs/legal/acceptable-use). "
                 "Read them, then send {\"terms_version\": \"<version>\"} in the body; the body of the 403 names the current version and the links, "
                 "and the box on the sign-up page sends it. An account that accepted the current version at sign-up or with its last key needs "
                 "nothing more. Keys minted before the terms were asked keep working.",
    "THROTTLED": "429 Too Many Requests. Over the per-minute allowance (45 for a Free key, a fixed UTC clock minute) or the monthly allowance (1,000), "
                 "or over the keyed requests one network address may make in a UTC day across all its Free keys (1,000, the Free month). "
                 "Retry-After says when the window resets; the body is DRF's 'Request was throttled. Expected available in N seconds.' "
                 "What counts toward the month: keyed requests to data paths answered below 500 other than 403 and 429 (400 and 404 count); "
                 "the /api/v1/meta/ endpoints never count.",
    "NOT_FOUND": "404 Not Found. A detail route with a key that has no record ({\"detail\": \"Not found.\"}), or a path that is not routed. "
                 "On /api/v1/lapse/status/<patent_id>/ an unknown patent answers the same {\"detail\": \"Not found.\"}, and a v that never "
                 "existed answers {\"error\": true} with X-Status-Reason-Code NOT_FOUND. On /api/v1/structure/claims/<patent_id>/ (and on "
                 "/api/v1/structure/brief/<patent_id>/ and /api/v1/structure/counts/<patent_id>/) a patent "
                 "the data in service does not have, and a patent it has without claim text in the long-text file (a grant after that "
                 "file's last grant date), answer {\"error\": true} with X-Status-Reason-Code NOT_FOUND and the reason in X-Status-Reason. "
                 "On the S1-D endpoints (experimental) a patent the data in service does not have, a patent with neither claim "
                 "text nor a brief summary in the long-text file, and a locator with no text answer the same way. "
                 "Those answers carry NOT_FOUND as a header; on the others it is the problem details code.",
}
# Which codes the X-Status-Reason-Code header carries, and which appear only as the problem details code. Kept in step with
# openapi.json components.headers.X-Status-Reason-Code and llms-full.txt section 5 (patentref tools/gen_openapi.py).
ERROR_INDEX_NOTE = ("The X-Status-Reason-Code header carries ERR_Q, ERR_ES and ERR_NOT_IMPLEMENTED on the data endpoints; NOT_FOUND on "
                    "/api/v1/lapse/status/ for a v that never existed and on /api/v1/structure/claims/ for a patent without a claim tree, as "
                    "on /api/v1/structure/brief/ and /api/v1/structure/counts/; NOT_FOUND and ERR_NO_STRUCTURE_FILE on the S1-D endpoints "
                    "(/api/v1/structure/units/, /api/v1/structure/relations/, /api/v1/structure/locate/); "
                    "ERR_KEY, ERR_AUTH, ERR_SIGNUP_LIMIT and ERR_TERMS on the account endpoints under "
                    "/api/v1/meta/. A data endpoint's 403 and 429 and a detail route's 404 carry no code header, as upstream; the problem "
                    "details body names them ERR_KEY, THROTTLED and NOT_FOUND.")


def public_dir():
    return Path(getattr(settings, "LAPSE_PUBLIC_DIR", "/srv/lapse/public"))


def licenses_path():
    return Path(getattr(settings, "LAPSE_LICENSES_PATH", "/srv/lapse/LICENSES.md"))


def _serve(path, content_type):
    try:
        data = path.read_bytes()
    except OSError:
        resp = HttpResponse("not published yet\n", status=404, content_type="text/plain; charset=utf-8")
        resp["Cache-Control"] = "no-store"
        return resp
    resp = HttpResponse(data, content_type=content_type)
    resp["Cache-Control"] = CACHE
    resp["Access-Control-Allow-Origin"] = "*"
    return resp


@require_safe   # release AJ (PatentRef 1.27.0): GET and HEAD (HEAD answered 405 before); Caddy sends the HEAD answer without its body
def public_file(request, name):
    if name == LICENSES_NAME:
        return _serve(licenses_path(), "text/markdown; charset=utf-8")
    ct = PUBLIC_FILES.get(name)
    if not ct:
        return HttpResponse("not found\n", status=404, content_type="text/plain; charset=utf-8")
    return _serve(public_dir() / name, ct)


INDEXNOW_NAME = "indexnow.txt"   # release AH: the IndexNow key, one line, in the patentref repo's public/ (public by design)
INDEXNOW_KEY = re.compile(r"[0-9a-f]{32}")
INDEXNOW_CACHE = "public, max-age=86400"


def indexnow_key():
    """The IndexNow key the site names (release AH, PatentRef 1.25.0): the opening line of public/indexnow.txt in the patentref
    clone (LAPSE_PUBLIC_DIR), when it is 32 lower-case hex characters; None otherwise. The key is public by design: the search
    engines that take IndexNow notices read it at https://patentref.io/<key>.txt to check that a notice comes from this site."""
    try:
        key = (public_dir() / INDEXNOW_NAME).read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    return key if INDEXNOW_KEY.fullmatch(key) else None


@require_safe   # release AJ (PatentRef 1.27.0): GET and HEAD (HEAD answered 405 before)
def indexnow_file(request, key):
    """GET /<key>.txt (release AH): the IndexNow key file at the site root, the key as its only line, for the one key
    public/indexnow.txt names; any other 32-character name answers 404 as before. No key needed. Since release AJ HEAD answers
    the same status and headers without the body, as a crawler checking the file may ask."""
    if key != indexnow_key():
        return HttpResponse("not found\n", status=404, content_type="text/plain; charset=utf-8")
    resp = HttpResponse(key + "\n", content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = INDEXNOW_CACHE
    return resp


def wants_html(request):
    """True when the client prefers text/html to text/plain, as a browser does. No Accept header, */* (curl, most HTTP
    libraries) and text/plain keep the plain text."""
    return request.get_preferred_type(["text/plain", "text/html"]) == "text/html"


@require_GET
def error_docs(request, code=""):
    code = (code or "").upper().strip("/")
    status = 200
    if not code:
        body = "PatentRef API error codes (X-Status-Reason-Code; the RFC 9457 problem type is https://patentref.io/docs/errors/<CODE>)\n\n"
        body += "\n".join(f"{k}\n  {v}\n" for k, v in ERROR_CODES.items())
        body += "\n" + ERROR_INDEX_NOTE + "\n"
        body += "\nSend Accept: application/problem+json on any request to receive errors as problem details objects; the upstream body "
        body += "{\"error\": true} and the headers X-Status-Reason and X-Status-Reason-Code are the default. Full guide: https://patentref.io/llms-full.txt\n"
    elif code in ERROR_CODES:
        body = f"{code}\n{ERROR_CODES[code]}\nAll codes: https://patentref.io/docs/errors/\n"
    else:
        status, body = 404, f"unknown code {code}; see https://patentref.io/docs/errors/\n"
    if wants_html(request):
        from lapse_accounts.views import _data_version  # here, not at the top: views imports this module

        version, as_of = _data_version()
        ctx = {"code": code, "text": ERROR_CODES.get(code, ""), "unknown": status == 404, "codes": list(ERROR_CODES.items()),
               "note": ERROR_INDEX_NOTE, "data_version": version, "as_of": as_of, "footer_lines": footer_lines()}
        if status == 200:   # release AE: the link preview (none on the noindex page of an unknown code)
            from lapse_accounts import previews

            ctx["preview"] = previews.site_page(f"API error code {code}" if code else "API error codes", previews.error_description(code),
                                                f"/docs/errors/{code}")
        resp = HttpResponse(render_to_string("lapse_accounts/errors.html", ctx), status=status, content_type="text/html; charset=utf-8")
    else:
        resp = HttpResponse(body, status=status, content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = CACHE
    resp["Vary"] = "Accept"
    return resp


# ---------------------------------------------------------------- footer from LICENSES.md

_footer_cache = {"at": 0.0, "lines": None, "mtime": None}

# The register numbers its sections ("## 5. Attribution lines"); an unnumbered heading is accepted too.
# Gate 1.11 re-audit 2026-10-08: the first form matched only the unnumbered heading, so every page
# showed the fallback. The section runs to the next level-2 heading or the end of the file.
ATTRIBUTION_HEADING = re.compile(r"^##[ \t]+(?:\d+(?:\.\d+)*\.?[ \t]+)?Attribution lines[ \t]*$(.*?)(?=^##[ \t]|\Z)", re.M | re.S)


def footer_lines(now=None):
    """The attribution lines of LICENSES.md (its "Attribution lines" section, numbered or not, one bullet
    per line), re-read when the file changes (checked at most once a minute). Fallback: the fixed
    PatentsView line."""
    now = now or time.time()
    p = licenses_path()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return list(FALLBACK_FOOTER)
    if _footer_cache["lines"] is not None and _footer_cache["mtime"] == mtime and now - _footer_cache["at"] < 60:
        return _footer_cache["lines"]
    lines = []
    try:
        text = p.read_text(encoding="utf-8")
        m = ATTRIBUTION_HEADING.search(text)
        if m:
            for ln in m.group(1).splitlines():
                ln = ln.strip()
                if ln.startswith("- "):
                    lines.append(ln[2:].strip())
    except OSError:
        lines = []
    if not lines:
        lines = list(FALLBACK_FOOTER)
    _footer_cache.update({"at": now, "lines": lines, "mtime": mtime})
    return lines


# ---------------------------------------------------------------- /api/v1/meta/

def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _build_rows():
    try:
        from API.search_sqlite import LapseSQLiteSearch

        s = LapseSQLiteSearch.from_django_settings()
        version = s.data_version()
    except Exception:
        return {}, getattr(settings, "LAPSE_DATA_VERSION", "") or ""
    try:
        rows = dict(s.connection().execute("SELECT k, v FROM _lapse_build").fetchall())
    except Exception:  # a file built before the runner has no stamp table
        rows = {}
    return rows, version


def _weekly_grants(rows):
    """PatentRef 4.7: what the served file carries beyond the PatentsView release (the weekly grant overlay of the
    patentref runner, lapse/grants.py), from its _lapse_build rows; None for a file without it."""
    try:
        weeks = json.loads(rows.get("grants") or "[]")
    except ValueError:
        return None
    if not weeks:
        return None
    return {"patentsview_through": rows.get("pv_through"), "weekly_grants_through": rows.get("grants_through"),
            "weeks": len(weeks), "patents": sum(int(w.get("patents") or 0) for w in weeks),
            "source": "USPTO Patent Grant Full Text Data, weekly (ODP product PTGRXML)",
            "names": "inventor, assignee and attorney names of these patents are as printed, with no ids and "
                     "disambiguated: false, until a PatentsView release covers them"}


def _version_key(v):
    m = re.fullmatch(r"([0-9]{8})\.([0-9]+)", str(v or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def served_versions(api_dir):
    """Every data_version the swap journal says was put in service (a swap or a rollback to it)."""
    out = set()
    try:
        with open(os.path.join(api_dir, "swap_journal.jsonl"), encoding="utf-8") as fh:
            for line in fh:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("op") in ("swap", "rollback") and j.get("data_version"):
                    out.add(str(j["data_version"]))
    except OSError:
        pass
    return out


def superseded_versions(builds, version, served=()):
    """The READY builds other than the one in service, except a newer build that was never served: that one is
    the next build waiting for its swap, not a superseded one (gate 2.7: build 20261006.4 was listed as
    superseded while 20261006.2 served, so `?v=20261006.4` would have shown the superseded banner before it
    ever served). A newer build the journal shows in service once (a swap later rolled back) stays superseded.
    When either version is not of the form YYYYMMDD.N every other READY build counts, as before."""
    cur = _version_key(version)
    out = []
    for b in builds or []:
        v = b.get("data_version")
        if b.get("status") not in ("READY", "READY_WITH_FLAGS") or not v or v == version:
            continue
        k = _version_key(v)
        if cur is not None and k is not None and k > cur and v not in served:
            continue
        out.append(v)
    return sorted(out)


# The data sets a build can lack, in the order /api/v1/meta/ lists them under "deferred", each with the routes that answer
# 501 ERR_NOT_IMPLEMENTED without it. Public text: no internal references (2026-10-11 audits, finding G1). The list is
# what the served files lack (their _lapse_indices), so a build that adds a data set drops it here by itself.
DEFERRABLE_SETS = (
    ("publications", "publications: pre-grant publications (/api/v1/publication/, /api/v1/publication/rel_app_text/ and the "
                     "pg_claim, pg_brf_sum_text, pg_detail_desc_text and pg_draw_desc_text endpoints), deferred to a later build"),
    ("cpc_classes", "cpc_classes: /api/v1/cpc_class/ (each patent's CPC classes come in its cpc_current and cpc_at_issue groups)"),
    ("cpc_subclasses", "cpc_subclasses: /api/v1/cpc_subclass/ (each patent's CPC subclasses come in its cpc_current and cpc_at_issue groups)"),
    ("uspc_mainclasses", "uspc_mainclasses: /api/v1/uspc_mainclass/ (each patent's USPC main classes come in its uspc_at_issue group)"),
    ("wipo", "wipo: /api/v1/wipo/ (each patent's WIPO fields come in its wipo group)"),
)
DELTA_NOTE = ("rows per table of the build in service (next) against the build it replaced (current), as the build step counted "
              "them; empty for a build that recorded no counts")


def served_indices():
    """The data sets the served search file and the attached long-text file carry (their _lapse_indices), or None when
    the files cannot be read."""
    try:
        from API.search_sqlite import LapseSQLiteSearch, _has_schema

        con = LapseSQLiteSearch.from_django_settings().connection()
        out = {r[0] for r in con.execute("SELECT idx FROM main._lapse_indices")}
        if _has_schema(con, "txt"):
            try:
                out |= {r[0] for r in con.execute("SELECT idx FROM txt._lapse_indices")}
            except Exception:
                pass
        return out
    except Exception:
        return None


def deferred_sets(present=None):
    """The "deferred" list of /api/v1/meta/: each data set of DEFERRABLE_SETS the served files lack; all of them when the
    files cannot be read."""
    return [text for idx, text in DEFERRABLE_SETS if present is None or idx not in present]


def _rules_version():
    """The rules dataset version in service (PatentRef 11.4), from the patentref clone; None when it cannot be read."""
    try:
        from API.lapse_rules import rules_version

        return rules_version()
    except Exception:
        return None


def release_and_as_of(version, rows, side):
    """(release, as_of) of the build in service, by the one rule GET /api/v1/meta/ and every page header follow: the release
    (YYYYMMDD, the newest release date among the build's inputs) of the runner's sidecar when the sidecar describes the
    served file, else the served file's _lapse_build row, else the date part of the data version; as_of is that date as
    YYYY-MM-DD, or None."""
    if side.get("data_version") not in (None, version):
        side = {}
    release = side.get("release") or rows.get("release") or (version.split(".")[0] if version[:8].isdigit() else "")
    as_of = f"{release[:4]}-{release[4:6]}-{release[6:8]}" if len(release) == 8 and release.isdigit() else None
    return release, as_of


_as_of_cache = {"key": None, "as_of": None}


def build_as_of(version=None):
    """The as_of of GET /api/v1/meta/ for the build in service (YYYY-MM-DD, or None), read as meta_facts() reads it. Every
    page header shows it beside the data version (release AD, PatentRef 1.22.0: until then the headers showed the served
    file's modification day, the day the build was made, while the build facts and the docs showed the as-of date, a day
    earlier for build 20261027.2). The sidecar is read again when the data version, the build row or the sidecar's
    modification time changes."""
    p = getattr(settings, "LAPSE_STATUS_PATHS", {})
    api_dir = p.get("api_dir", "/data/api")
    sidecar = p.get("current_sidecar", f"{api_dir}/snapshot_current.json")
    rows, served = _build_rows()
    version = version or served or rows.get("data_version") or "unversioned"
    try:
        mtime = os.path.getmtime(sidecar)
    except OSError:
        mtime = None
    key = (version, rows.get("release"), sidecar, mtime)
    if _as_of_cache["key"] == key:
        return _as_of_cache["as_of"]
    as_of = release_and_as_of(version, rows, _read_json(sidecar) or {})[1]
    _as_of_cache.update(key=key, as_of=as_of)
    return as_of


def meta_facts():
    p = getattr(settings, "LAPSE_STATUS_PATHS", {})
    api_dir = p.get("api_dir", "/data/api")
    lapse_data = p.get("lapse_data", "/data/lapse")
    rows, version = _build_rows()
    version = version or rows.get("data_version") or "unversioned"
    side = _read_json(p.get("current_sidecar", f"{api_dir}/snapshot_current.json")) or {}
    if side.get("data_version") not in (None, version):
        side = {}  # the sidecar describes another file; show only what the served file says
    versions = _read_json(f"{lapse_data}/refresh_versions.json") or {"builds": []}
    release, as_of = release_and_as_of(version, rows, side)
    superseded = superseded_versions(versions.get("builds", []), version, served_versions(api_dir))
    delta = []
    for row in (side.get("counts") or {}).get("api", []):
        try:
            table, cur, nxt, verdict = row[0], row[1], row[2], row[3]
        except (IndexError, TypeError):
            continue
        cur_i = int(cur) if cur is not None else None
        nxt_i = int(nxt) if nxt is not None else None
        d = (nxt_i - cur_i) if cur_i is not None and nxt_i is not None else None
        delta.append({"table": table, "current": cur_i, "next": nxt_i,
                      "added": max(d, 0) if d is not None else None, "removed": max(-d, 0) if d is not None else None, "verdict": verdict})
    weekly = _weekly_grants(rows)
    sha = (side.get("sha256") or {}).get("api") if isinstance(side.get("sha256"), dict) else side.get("sha256")
    prev = side.get("previous")
    prev_version = None
    if prev:
        m = re.search(r"snapshot_([0-9]{8}\.[0-9]+)\.db", str(prev))
        prev_version = m.group(1) if m else os.path.splitext(os.path.basename(str(prev)))[0]
    return {
        "service": "PatentRef API", "base": "https://patentref.io/api/v1/",
        "data_version": version, "build_id": side.get("build_id") or rows.get("build_id"),
        "release": release or None, "as_of": as_of,
        "refreshed_at": side.get("swapped_at"), "built_at": side.get("built_at"),
        "snapshot_sha256": sha, "index_set": rows.get("index_set"),
        "previous_version": prev_version, "superseded_versions": sorted(superseded),
        "delta": delta, "delta_note": DELTA_NOTE,
        "fee": side.get("fee") or None,
        "weekly_grants": weekly,
        "deferred": deferred_sets(served_indices()),
        "rules_version": _rules_version(),
        "attribution": footer_lines()[0],
        "licenses_url": "https://patentref.io/LICENSES.md",
        "guide": "https://patentref.io/llms-full.txt", "openapi": "https://patentref.io/openapi.json",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


# The build facts change at every swap, so no cache may answer them without asking the API (PatentRef 1.18.0). Until then
# the answer said "public, max-age=60", and on 2026-10-27 a reader was shown, at 14:05 UTC, a copy of the answer from before
# that morning's 06:56 UTC swap (data_version 20261020.2) while the API served 20261027.1: no request for /api/v1/meta/
# reached the API between 11:22 and 15:13 UTC that day (the request log), so the copy came from a cache on the way.
# generated_at says when the API produced an answer.
META_CACHE = "no-cache"


@require_GET
def meta_index(request):
    body = meta_facts()
    resp = JsonResponse(body, json_dumps_params={"indent": 1})
    resp["Cache-Control"] = META_CACHE
    resp["Access-Control-Allow-Origin"] = "*"
    resp["X-Data-Version"] = body["data_version"]
    return resp
