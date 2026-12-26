
"""PatentRef's maintenance fee report, the renewal report (release AU): for a list of US patents, each patent's three
maintenance fee windows with what the USPTO fee record shows for each, the fee at each entity size and the grace-period
surcharge, the next fee, the lapse and what the record leaves open for reinstatement, and how often owners of similar
patents paid each fee.

  POST /api/v1/renewal/   a JSON body: {"patents": [...] or "<a pasted list>", "output": "json" (the default) or "csv"}
  GET  /api/v1/renewal/?patents=...&output=   the same fields as parameters

The engine is the patentref clone's lapse.renewal (LAPSE_REPO_DIR, the clone whose lapse.expiry serves the status record):
it reads the stored lapse group of release AP (cat.lapse_index and cat.fee_windows, the fee record's date in the catalog's
meta as fee_events_newest), the fee table data/us_maintenance_fees.json (every amount with its source and date) and the
peer table cat.fee_peer_rates. Nothing is stored per request. On a catalog without the stored group the path answers 501.

Limits while reports have no charge (Aaron's decisions of 2026-12-23 and 2026-12-24): up to LAPSE_RENEWAL_FREE_PATENTS (10)
utility or reissue patents the data holds in one report (design, plant and other kinds, numbers that are no patent and
patents the data lacks are listed and not counted), at most LAPSE_RENEWAL_PAID_MAX (250) numbers read, and
LAPSE_RENEWAL_FREE_PER_DAY (5) reports a UTC day per account (keys minted from an account; the operator's own keys have no
daily count). A list over the free limit answers 400 with the price that will apply (LAPSE_RENEWAL_PRICE_USD, one settings
value, text only: no charge and no payment path exists in this release). A report refused or failed after its daily slot
was taken gives the slot back. Same key, throttles, metering (one request toward the month) and error forms as every
/api/v1/ data path. The record page (/p/<id>/) shows the same block for its one patent with no key and no count
(fee_block).
"""
import csv
import io
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

from django.conf import settings
from django.http import HttpResponse
from rest_framework.exceptions import ParseError
from rest_framework.response import Response
from rest_framework.views import APIView

from API import lapse_group, lapse_wording
from API.lapse_triage import Refusal, _strings, parse_patent_list
from API.lapse_views import _as_of, _error, base_url
from API.search import get_searcher

logger = logging.getLogger(__name__)

FIELDS = ("patents", "output")
OUTPUTS = ("json", "csv")
UNREAD_SHOWN = 20
CACHE_CONTROL = "private, max-age=60"
DAY_SCOPE = "renewalday"
SCHEMA = "cat"
PATENT_CENTER = "https://patentcenter.uspto.gov/applications?patentNumber={pid}"
# the fields whose values are the patent's words or the request's, left out of the wording check
QUOTED_FIELDS = frozenset({"title", "owner_at_grant", "unread", "not_counted", "export"})
OWNER_FIELDS = ["patent_id", "assignees.raw_assignee_organization", "assignees.raw_assignee_individual_name_first",
                "assignees.raw_assignee_individual_name_last", "assignees.assignee_organization",
                "assignees.assignee_individual_name_first", "assignees.assignee_individual_name_last"]
_local = threading.local()


def free_patents():
    return int(getattr(settings, "LAPSE_RENEWAL_FREE_PATENTS", 10))


def free_per_day():
    return int(getattr(settings, "LAPSE_RENEWAL_FREE_PER_DAY", 5))


def price_usd():
    return int(getattr(settings, "LAPSE_RENEWAL_PRICE_USD", 20))


def paid_max():
    return int(getattr(settings, "LAPSE_RENEWAL_PAID_MAX", 250))


def uspto_fees_url():
    return getattr(settings, "LAPSE_RENEWAL_USPTO_FEES_URL", "https://fees.uspto.gov/MaintenanceFees/")


def limits():
    """The limits and the price as the report, the page and the docs state them."""
    return {"free_patents": free_patents(), "free_reports_a_day": free_per_day(), "price_usd": price_usd(),
            "priced_patents": {"from": free_patents() + 1, "to": paid_max()}, "paid_reports": "not open yet"}


def price_line():
    lim = limits()
    return (f"Up to {lim['free_patents']} patents: no charge, {lim['free_reports_a_day']} reports a day per account. "
            f"{lim['priced_patents']['from']} to {lim['priced_patents']['to']} patents: {lim['price_usd']} USD a report, once "
            "paid reports open.")


def today():
    """The report's date: today in UTC (tests pin it)."""
    return datetime.now(timezone.utc).date().isoformat()


def renewal_module():
    """`lapse.renewal` from the patentref clone; None when it is not importable (a clone before release AU)."""
    mod = getattr(_local, "renewal", None)
    if mod is not None:
        return mod
    if lapse_group.expiry_module() is None:   # puts the clone on the path, as the status record does
        return None
    try:
        from lapse import renewal
    except ImportError:
        d = lapse_group.repo_dir()
        if d and d not in sys.path and os.path.isdir(d):
            sys.path.insert(0, d)
        try:
            from lapse import renewal
        except ImportError:
            return None
    _local.renewal = renewal
    return renewal


TOP_NOTES = (
    "Facts from the USPTO record and the USPTO fee schedule, with their dates and sources. This report is information from "
    "USPTO data as of the dates shown; it is not legal advice and does not say whether to pay a fee.",
    "The fee record is the USPTO maintenance fee file read for the data in service; a payment made after its date does not "
    "show here. USPTO Patent Center shows the record as it stands now.",
    "The amounts are those of the USPTO fee schedule in force on the report's date; the amount due is the one in force on the "
    "day of payment.",
    "Entity size: as the USPTO fee record shows it, the size of each payment, and for an unpaid fee the size on file at the fee "
    "record's date. Which size applies is set by 37 CFR 1.27 and 1.29.",
    "Owner at grant: the assignee printed on the patent when it was granted (the PatentsView name where the record holds no "
    "printed one); later transfers are not in this report.",
    "Similar patents: patents granted in the three latest years whose grace period for the fee has ended, with the same lead "
    "CPC subclass and owner type at grant, or the subclass alone or the CPC class when that group has fewer than 100 patents. "
    "The line describes other patents, not the one in the row.",
)


# ---------------------------------------------------------------- reading the request

def read_input(params):
    """The request's fields, read and bounded, or Refusal (400 ERR_Q)."""
    unknown = sorted(k for k in params if k not in FIELDS)
    if unknown:
        raise Refusal(f"Unknown field {unknown[0]!r}: the renewal report takes {', '.join(FIELDS)}")
    output = params.get("output") or "json"
    if output not in OUTPUTS:
        raise Refusal("'output' must be json or csv")
    patents = _strings(params.get("patents"), "patents")
    if not patents or not any(x.strip() for x in patents):
        raise Refusal(f"Send 'patents': up to {free_patents()} US patent numbers, as a list or as pasted text")
    ids, unread, repeated = [], [], 0
    for item in patents:
        got, bad = parse_patent_list(item)
        unread += bad
        for pid in got:
            if pid in ids:
                repeated += 1
            else:
                ids.append(pid)
    if not ids:
        raise Refusal("No patent number could be read in 'patents'")
    if len(ids) > paid_max():
        raise Refusal(f"At most {paid_max()} patent numbers in one report; this list has {len(ids)}")
    return {"ids": ids, "unread": unread, "repeated": repeated, "output": output}


# ---------------------------------------------------------------- the report

def _ph(n):
    return ",".join("?" * n)


def patents_for(con, ids):
    """{patent_id: (title, grant date, filing date)} for the ids the API file holds."""
    out = {}
    for i in range(0, len(ids), 500):
        part = [str(x) for x in ids[i:i + 500]]
        for pid, title, pdate, fdate in con.execute(
                "SELECT p.patent_id, p.patent_title, p.patent_date, (SELECT filing_date FROM patents__application a "
                f'WHERE a."_pid" = p.patent_id ORDER BY a."_ord" LIMIT 1) FROM patents p WHERE p.patent_id IN ({_ph(len(part))})', part):
            out[str(pid)] = (title, pdate, fdate)
    return out


def _person(first, last):
    return " ".join(x for x in (first, last) if x)


def owners_for(searcher, ids):
    """{patent_id: the assignee as printed on the grant (else the PatentsView label)}, the first assignee of each, read as the
    record page reads it; empty when the read fails."""
    if not ids:
        return {}
    try:
        ans = searcher.search("patents", {"terms": {"patent_id": list(ids)}}, OWNER_FIELDS, len(ids), None, None)
        hits = ans["hits"]["hits"]
    except Exception:  # noqa: BLE001 - the report shows the catalog's name instead
        return {}
    out = {}
    for h in hits:
        src = h.get("_source") or {}
        for a in src.get("assignees") or []:
            name = (a.get("raw_assignee_organization")
                    or _person(a.get("raw_assignee_individual_name_first"), a.get("raw_assignee_individual_name_last"))
                    or a.get("assignee_organization")
                    or _person(a.get("assignee_individual_name_first"), a.get("assignee_individual_name_last")))
            if name:
                out[str(src.get("patent_id"))] = name
                break
    return out


def reissue_links(con, ids):
    """{reissue id: (the patent it reissued, that patent's grant date)}: release AP's own lookup (lapse_index.reissue_parents)."""
    if not any(str(i).upper().startswith("RE") for i in ids):
        return {}
    try:
        from lapse import lapse_index
    except ImportError:
        return {}
    return lapse_index.reissue_parents(con, ids)


def build_report(searcher, req, base, day=None, count_limit=True):
    """The report answer for a read request, or Refusal (501 without the stored fee windows, 503 without the engine or the
    fee table, 400 over the free limit when count_limit)."""
    R = renewal_module()
    if R is None:
        raise Refusal("The renewal report is not available on this server.", "ERR_ES", 503)
    con = searcher.connection()
    data_version = searcher.data_version() or ""
    cat = searcher.catalog_facts()
    if not cat or not cat.get("stored"):
        raise Refusal("Endpoint not implemented: the renewal report reads the stored fee windows (lapse_index and fee_windows of "
                      "the catalog), which the data in service does not carry; GET /api/v1/meta/ shows the data in service",
                      "ERR_NOT_IMPLEMENTED", 501)
    try:
        fees = R.load_fees()
    except (OSError, ValueError) as e:
        logger.error("renewal: the fee table could not be read: %s", e)
        raise Refusal("The renewal report's fee table could not be read.", "ERR_ES", 503) from None
    day = day or today()
    ids = req["ids"]
    as_of = cat.get("as_of") or _as_of(searcher)
    fee_as_of = cat.get("fee_events_newest") or as_of
    pats = patents_for(con, ids)
    stored, wins = R.read_stored(con, SCHEMA, ids)
    found = {pid: (pid in pats or pid in stored) for pid in ids}
    counted = [pid for pid in ids if R.counted(pid, found[pid])]
    if count_limit and len(counted) > free_patents():
        lim = limits()
        raise Refusal(f"A report with no charge takes up to {lim['free_patents']} utility or reissue patents; this list has "
                      f"{len(counted)}. Reports of {lim['priced_patents']['from']} to {lim['priced_patents']['to']} patents "
                      f"will cost {lim['price_usd']} USD a report once paid reports open; they are not open yet.")
    owned = [pid for pid in ids if found[pid]]
    catrows = R.read_catalog(con, SCHEMA, owned)
    printed = owners_for(searcher, owned)
    links = reissue_links(con, owned)
    cpcs = [(catrows.get(pid) or {}).get("cpc") for pid in owned if R.kind_of(pid) == "utility"]
    peer_rows = R.read_peers(con, SCHEMA, [c for c in cpcs if c])
    rows = []
    for i, pid in enumerate(ids, 1):
        title, grant, filing = pats.get(pid, (None, None, None))
        c = catrows.get(pid) or {}
        peers = None
        if R.kind_of(pid) == "utility" and c.get("cpc"):
            peers = {w: R.peer_pick(peer_rows, c["cpc"], c.get("assignee_type"), w) for w in R.WINDOWS}
        facts = {"found": found[pid], "title": title, "grant_date": grant, "filing_date": filing, "stored": stored.get(pid),
                 "windows": wins.get(pid, []), "reissue_of": links.get(pid), "owner": printed.get(pid) or c.get("assignee"),
                 "owner_type": c.get("assignee_type"), "peers": peers}
        row = R.build_row(pid, facts, fees, day, fee_as_of)
        permalink = f"{base}/p/{pid}?v={data_version}"
        row.update(row=i, permalink=permalink, links={"record": permalink, "uspto_patent_center": PATENT_CENTER.format(pid=pid)})
        rows.append(row)
    schedule = R.schedule_on(fees, day)
    body = {"error": False, "report": "maintenance_fees", "rule": R.RULE, "data_version": data_version, "as_of": as_of,
            "fee_record_as_of": fee_as_of, "report_date": day, "fee_schedule": R.fee_source(fees, schedule),
            "input": {"patents_read": len(ids), "repeated": req["repeated"], "unread": req["unread"][:UNREAD_SHOWN],
                      "unread_count": len(req["unread"]), "counted": len(counted),
                      "not_counted": [pid for pid in ids if pid not in counted]},
            "limits": limits(), "count": len(rows), "rows": rows, "totals": R.totals(rows, day),
            "notes": list(TOP_NOTES) + [R.DAY_RULE],
            "sources": [{"name": "USPTO maintenance fee events (PTMNFEE2)", "as_of": fee_as_of},
                        dict(R.fee_source(fees, schedule), name="USPTO Fee Schedule"),
                        {"name": "35 USC 41(b); 37 CFR 1.362; MPEP 2506", "url": "https://www.uspto.gov/web/offices/pac/mpep/s2506.html"},
                        {"name": "USPTO Patent Maintenance Fees Storefront", "url": uspto_fees_url()}]}
    body["summary"] = summary(body, R)
    body["export"] = {"columns": list(R.EXPORT_COLUMNS), "rows": R.export_rows(body)}
    return body


STATUS_ORDER = ("active", "expired_fee_nonpayment", "expired_term", "withdrawn", "unknown")


def summary(body, R):
    """The sentence above the cards, from the answer's own counts (the page's script shows it as given)."""
    inp, t = body["input"], body["totals"]
    lim = body["limits"]["free_patents"]
    n = inp["patents_read"]
    s = [f"{n} number{'' if n == 1 else 's'} read, {inp['counted']} counted toward the limit of {lim} utility or reissue patents."]
    if inp["repeated"]:
        s.append(f"{inp['repeated']} repeated number{'' if inp['repeated'] == 1 else 's'} read once.")
    if inp["unread_count"]:
        k = inp["unread_count"]
        s.append(f"{k} piece{'' if k == 1 else 's'} of the list read as no patent number (listed under input.unread).")
    missing = t["patents"] - t["found"]
    if missing:
        s.append(f"{missing} not in the data in service.")
    st = [f"{R.STATUS_TEXT[k]}: {t['by_status'][k]}" for k in STATUS_ORDER if t["by_status"].get(k)]
    if st:
        s.append("; ".join(st) + ".")
    due = t["due_within_a_year"]
    if due["patents"]:
        line = (f"Fees falling due from {due['from']} through {due['through']}, or in the grace period now: {due['patents']} "
                f"patent{'' if due['patents'] == 1 else 's'}, {R.money(due['usd'])} at the entity size on file")
        if due["entity_not_on_file"]:
            line += f", {due['entity_not_on_file']} of them with no entity size on file"
        s.append(line + ".")
    else:
        s.append(f"No fee of these patents falls due from {due['from']} through {due['through']}.")
    fs = body.get("fee_schedule") or {}
    s.append(f"Data version {body['data_version']}, fee record as of {body['fee_record_as_of']}, amounts from the USPTO fee "
             f"schedule effective {fs.get('effective_from')}.")
    return " ".join(s)


# ---------------------------------------------------------------- the wording rule and the export

def _skeleton(value, quoted=False):
    if isinstance(value, dict):
        return {k: _skeleton(v, quoted or k in QUOTED_FIELDS) for k, v in value.items()}
    if isinstance(value, list):
        return [_skeleton(v, quoted) for v in value]
    if isinstance(value, str):
        return "" if quoted else value
    return value


def own_words(body):
    """PatentRef's own words in an answer: every field name and every value but the patent's and the request's (and the
    export's values, which repeat the rows), plus the export's column names."""
    text = json.dumps(_skeleton(body), ensure_ascii=False)
    return text + " " + " ".join((body.get("export") or {}).get("columns") or [])


def wording_problems(text):
    R = renewal_module()
    return list(lapse_wording.check_banned(text)) + (R.banned_words(text) if R else [])


def to_csv(body):
    """The report as CSV, one row per patent: RFC 4180 (comma, CRLF, a field quoted when it holds a quote, a comma or a line
    break), UTF-8."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(body["export"]["columns"])
    for row in body["export"]["rows"]:
        w.writerow(row)
    return out.getvalue()


def encode(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def fee_block(searcher, pid, base):
    """The record page's fee block for one patent (no key, no count): its report row with the report's dates and sources, or
    None when the data in service cannot give one."""
    try:
        body = build_report(searcher, {"ids": [pid], "unread": [], "repeated": 0, "output": "json"}, base, count_limit=False)
    except Refusal:
        return None
    except Exception:  # noqa: BLE001 - the record page shows its record without the block
        logger.exception("record page %s: the fee block is not shown", pid)
        return None
    if wording_problems(own_words(body)):
        logger.error("record page %s: the fee block failed its wording check", pid)
        return None
    row = body["rows"][0]
    if not row["found"]:
        return None
    return {"row": row, "fee_record_as_of": body["fee_record_as_of"], "report_date": body["report_date"],
            "fee_schedule": body["fee_schedule"], "day_rule": body["notes"][-1], "free_patents": free_patents()}


# ---------------------------------------------------------------- the daily count per account

def _day_reserve(request):
    """((subject, window), None) when an account key's report of the day is reserved, (None, None) for a key without an
    account (no daily count), (False, seconds to wait) when the day's reports are used up."""
    from lapse_accounts import ratelimit, throttling

    subject, account, _ = throttling._key_subject(request)
    if not subject or not account:
        return None, None
    window, wait = ratelimit.minute_window(DAY_SCOPE, 86400, throttling.timer())
    subj = "renewal:" + subject
    count = ratelimit.bump(ratelimit.WINDOW_TABLE, subj, "win", window, free_per_day())
    if count is None:
        return False, wait
    if count == 1:
        ratelimit.drop_old_windows(subj, window)
    return (subj, window, count), None


def _day_refund(held):
    if held:
        from lapse_accounts import ratelimit

        ratelimit.refund(ratelimit.WINDOW_TABLE, held[0], "win", held[1])


def day_used_up(wait):
    resp = Response(status=429, data={"detail": f"Request was throttled. Expected available in {wait} seconds."})
    resp["Retry-After"] = str(wait)
    resp["X-Status-Reason"] = (f"Up to {free_per_day()} renewal reports a day per account while reports have no charge; the "
                               "count starts again at 00:00 UTC.")
    return resp


# ---------------------------------------------------------------- the route

class RenewalView(APIView):
    """GET and POST /api/v1/renewal/ (release AU)."""

    def get(self, request, format=None):
        params = {}
        for k in request.GET:
            vals = request.GET.getlist(k)
            params[k] = vals if len(vals) > 1 else vals[0]
        return self._answer(request, params)

    def post(self, request, format=None):
        try:
            data = request.data
        except ParseError as e:
            return _error(f"The body must be a JSON object: {e.detail}")
        if not isinstance(data, dict):
            return _error("The body must be a JSON object with 'patents'")
        params = dict(data)
        for k in request.GET:
            params.setdefault(k, request.GET.get(k))
        return self._answer(request, params)

    def _answer(self, request, params):
        t0 = time.monotonic()
        try:
            req = read_input(params)
        except Refusal as e:
            return _error(e.reason, e.code, e.status)
        held, wait = _day_reserve(request)
        if held is False:
            return day_used_up(wait)
        try:
            body = build_report(get_searcher(), req, base_url(request))
        except Refusal as e:
            _day_refund(held)
            return _error(e.reason, e.code, e.status)
        except Exception:
            _day_refund(held)
            raise
        bad = wording_problems(own_words(body))
        if bad:   # a template defect must not leave the process
            _day_refund(held)
            logger.error("renewal: wording check failed: %s", ", ".join(bad))
            return _error(f"wording check failed: {', '.join(bad)}", "ERR_ES", 500)
        if req["output"] == "csv":
            resp = HttpResponse(to_csv(body).encode("utf-8"), content_type="text/csv; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="patentref-renewal-{body["data_version"]}.csv"'
        else:
            resp = HttpResponse(encode(body), content_type="application/json")
        resp["Cache-Control"] = CACHE_CONTROL
        if held:
            resp["X-Renewal-Reports-Left-Today"] = str(max(0, free_per_day() - held[2]))
        resp["Server-Timing"] = f'renewal;desc="{body["count"]} patents";dur={(time.monotonic() - t0) * 1000:.1f}'
        return resp
