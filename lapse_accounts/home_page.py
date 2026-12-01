"""Release AK (PatentRef 1.28.0): the home page's live blocks, for the re-skin of the home page to the canvas of 2026-11-05
(the build note claude/patentref_reskin_build_note_home_2026-11-05.md, C:\\anitw\\reskin\\). Every number on the page is read
when the page is made, as the note's table "Live, never typed in" says:

  provenance line   data version and as-of (the build facts), API version (openapi.json info.version)
  claim excerpt     claim 1 of US 12514139 from the claim tree the record page draws (its lead and each element with its
                    offsets and its anchor on the record page), with the structure version and the text data version
  trust strip       status.json: external_check.state, uptime_official.uptime_percent and uptime_official.clock_start
  triage table      the triage engine itself (POST /api/v1/structure/triage/'s build_table) for US 12514139 and US 9265192
                    against disc, density and ground penetrating radar: each row's status and each cell's position and earliest
                    mention (claim_id, start, end)
  changes           the five newest "## version (date)" headings of changes.txt
  trust block       data version, as-of, text data version, structure version

The claim excerpt and the triage table are built once per worker and data and text version; the status figures come from
status.cached() (60 s). A block that cannot be read is left out, never typed in.
"""
import json
import re
import threading

from lapse_accounts import public

EXCERPT_PATENT = "12514139"
TRIAGE = {"patents": ["12514139", "9265192"], "components": ["disc", "density", "ground penetrating radar"]}
_lock = threading.Lock()
_blocks = {"key": None, "excerpt": None, "triage": None}
_api = {"mtime": None, "version": None}
CHANGES_HEAD = re.compile(r"^## ([0-9]+\.[0-9]+\.[0-9]+) \(([0-9]{4}-[0-9]{2}-[0-9]{2})\)$", re.M)
STATUS_KIND = {"active": "active", "expired_term": "expired", "withdrawn": "expired", "unknown": "expired",
               "expired_fee_nonpayment": "lapsed"}


def api_version():
    """openapi.json's info.version in the patentref clone (llms.txt names the same value), read again when the file changes."""
    p = public.public_dir() / "openapi.json"
    try:
        mtime = (str(p), p.stat().st_mtime)
    except OSError:
        return None
    with _lock:
        if _api["mtime"] == mtime:
            return _api["version"]
    try:
        v = json.loads(p.read_text(encoding="utf-8")).get("info", {}).get("version")
    except (OSError, ValueError):
        v = None
    with _lock:
        _api.update(mtime=mtime, version=v)
    return v


def changes(n=5):
    """The n newest (version, date) headings of changes.txt (it runs newest to oldest)."""
    try:
        text = (public.public_dir() / "changes.txt").read_text(encoding="utf-8")
    except OSError:
        return []
    return CHANGES_HEAD.findall(text)[:n]


def _excerpt(searcher):
    from API import lapse_permalinks as P

    tree = P.graph_for(searcher, EXCERPT_PATENT)
    if tree.state != P.OK:
        return None
    claims = sorted(tree.graph["claims"], key=lambda c: (c["number"] != 1, c.get("sequence", 0)))
    claim = claims[0]
    lead, lines = P.layout(claim)
    # as the record page prints it (lapse_permalinks._claim_html): the claim number as printed apart from the lead, and each
    # element's row as its label, the element itself (text[start:end], the link) and its separator ("; and")
    body = int(claim.get("body_start") or 0)
    no = lead[:body] if 0 < body <= len(lead) and lead[:body].strip().rstrip(".").isdigit() else ""
    return {"pid": EXCERPT_PATENT, "number": claim["number"], "anchor": P.claim_anchor(claim), "lead": lead[len(no):].strip(),
            "lines": [{"anchor": ln["anchor"], "head": ln["head"].strip(), "text": ln["text"], "sep": ln["tail"].rstrip(),
                       "start": int(ln["anchor"].rsplit("-", 2)[-2]), "end": int(ln["anchor"].rsplit("-", 1)[-1])} for ln in lines],
            "structure_version": tree.graph.get("structure_version"), "text_data_version": tree.graph.get("text_data_version")}


def _status_line(s):
    if not s:
        return None
    basis = s.get("basis")
    basis = ", ".join(str(b) for b in basis) if isinstance(basis, list) else (str(basis) if basis else "")
    # the build note's table: per row, status, basis and expiry_date_estimated (a fee lapse's date is in the basis)
    return {"status": s.get("status"), "kind": STATUS_KIND.get(s.get("status"), "expired"), "basis": basis,
            "date": s.get("expiry_date_estimated")}


def _triage(searcher, base):
    from API import lapse_triage

    req = lapse_triage.read_input({"patents": TRIAGE["patents"], "components": TRIAGE["components"]})
    body, _info = lapse_triage.build_table(searcher, req, base)
    if not body.get("complete") or lapse_triage.wording_problems(lapse_triage.own_words(body)):
        return None
    rows = []
    for p in body.get("patents") or []:
        cells = []
        for c in p.get("cells") or []:
            q = c.get("quote") or {}
            cid = q.get("claim_id") or ""
            i = cid.find("-c")
            anchor = cid[i + 1:] if i >= 0 else ""   # c<n>: the claim's anchor on the record page (lapse_permalinks.claim_anchor)
            cells.append({"position": c.get("position"), "claim_id": anchor, "anchor": anchor,
                          "start": q.get("start"), "end": q.get("end"), "quote": q.get("text")})
        rows.append({"pid": p.get("patent_id"), "title": p.get("title"), "status": _status_line(p.get("status")),
                     "built": bool(p.get("built")), "cells": cells})
    return {"components": TRIAGE["components"], "rows": rows,
            "data": json.dumps({"components": TRIAGE["components"],
                                "rows": [{"patent_id": r["pid"], "title": r["title"], "status": (r["status"] or {}).get("status"),
                                          "cells": [{"component": k, "position": c["position"], "claim_id": c["claim_id"],
                                                     "start": c["start"], "end": c["end"]} for k, c in zip(TRIAGE["components"], r["cells"])]}
                                         for r in rows]}, ensure_ascii=False, separators=(",", ":"))}


def blocks(request):
    """{excerpt, triage}: the two blocks built from the data, once per worker and data and text version; either may be None."""
    from API.lapse_views import base_url
    from API.search import get_searcher

    try:
        searcher = get_searcher()
        key = (searcher.data_version(), searcher.text_data_version())
    except Exception:  # noqa: BLE001 - the home page never fails on a block
        return {"excerpt": None, "triage": None}
    with _lock:
        if _blocks["key"] == key:
            return {"excerpt": _blocks["excerpt"], "triage": _blocks["triage"]}
    out = {}
    for name, fn in (("excerpt", lambda: _excerpt(searcher)), ("triage", lambda: _triage(searcher, base_url(request)))):
        try:
            out[name] = fn()
        except Exception:  # noqa: BLE001 - a block that cannot be built is left out
            out[name] = None
    if out["excerpt"] is not None and out["triage"] is not None:
        with _lock:
            _blocks.update(key=key, **out)
    return out


def trust():
    """The trust strip's live figures from status.json, or None while the status answer cannot be read."""
    try:
        from lapse_accounts import status

        data = status.cached()
    except Exception:  # noqa: BLE001
        return None
    if not data:
        return None
    ext, off = data.get("external_check") or {}, data.get("uptime_official") or {}
    pct = off.get("uptime_percent")
    return {"state": ext.get("state"), "uptime": f"{pct:.1f}" if isinstance(pct, (int, float)) else None,
            "since": (off.get("clock_start") or "")[:10] or None}
