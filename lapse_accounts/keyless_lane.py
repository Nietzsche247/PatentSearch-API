"""The keyless lane of the hosted MCP server (release AO, PatentRef 1.32.0).

PatentRef's hosted MCP server (patentref-mcp 0.7.0 in hosted mode, the unit patentref-mcp.service on the same box, served
at https://patentref.io/mcp) answers a few keyless calls a day per caller: it keeps that allowance itself (per MCP
session for the Claude and ChatGPT platforms' addresses, per client address otherwise, the numbers in its config file)
and sends each call it admits here with the header X-PatentRef-Keyless: mcp and no key. This middleware answers such a
request through the API's own view without the key permission and without the key throttles, as the /try demo does
(lapse_accounts/demo.py), when all of these hold:

  - it comes from the box itself: REMOTE_ADDR is one of settings.LAPSE_KEYLESS_LANE_FROM (default the loopback addresses;
    the hosted server reaches the API at 127.0.0.1:8765, while the web server's container speaks from its own network,
    and the web server removes the header from every request it passes on: ops/caddy/render_site.sh);
  - it is a GET with no X-Api-Key, no Authorization and no cookie;
  - its path is one of the three the allowance names, with small pages: GET /api/v1/lapse/status/<patent_id>/ (the
    status record), GET /api/v1/lapse/similar with n at most LANE_MAX_ROWS, and GET /api/v1/patent/ with o.size at most
    LANE_MAX_ROWS.

A request that carries the header from the box but fails a rule answers 400 ERR_Q with the reason and runs nothing; the
header from anywhere else is ignored (the request goes on as any other and the view answers its 403 for a missing key).

The lane's answers are not usage. The request log writes their key prefix as KEYLESS_PREFIX, which no key can have (a key
prefix is letters and digits), and lapse_accounts.status.own_key_prefixes() names it beside the operator's keys, so the
status page's API figures, the structure layer's usage counter and the client counts leave them out the way they leave
out the service's own requests (counted under own_requests and the kind own). No account or key is metered and no month is
reserved (the request carries no key). The client's address (the last X-Forwarded-For entry the hosted server sets) still
meets the per-address limit on keyless requests (lapse_accounts.abuse, LAPSE_NOKEY_PER_MINUTE).
"""
import json
import re

from django.conf import settings
from django.http import HttpResponse

HEADER = "HTTP_X_PATENTREF_KEYLESS"
VALUE = "mcp"
KEYLESS_PREFIX = "mcp-keyless"
LANE_MAX_ROWS = 10
MARK = "_lapse_keyless_lane"
STATUS = re.compile(r"^/api/v1/lapse/status/[A-Za-z0-9]{1,16}/?$")
SIMILAR = re.compile(r"^/api/v1/lapse/similar/?$")
PATENTS = re.compile(r"^/api/v1/patent/?$")


def lane_from():
    v = getattr(settings, "LAPSE_KEYLESS_LANE_FROM", ("127.0.0.1", "::1"))
    return {a.strip() for a in (v.split(",") if isinstance(v, str) else v) if a.strip()}


def _bad(reason):
    resp = HttpResponse(b'{"error":true}', status=400, content_type="application/json")
    resp["X-Status-Reason"] = reason
    resp["X-Status-Reason-Code"] = "ERR_Q"
    return resp


def _whole(v, default=None):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return default
    return n


def why_not(request):
    """'' when a request from the box may take the lane, else the reason (the text of the 400)."""
    meta = request.META
    if request.method != "GET":
        return "the keyless lane answers GET only"
    if meta.get("HTTP_X_API_KEY") or meta.get("HTTP_AUTHORIZATION") or meta.get("HTTP_COOKIE"):
        return "the keyless lane takes no key, no Authorization and no cookie"
    path = request.path
    if STATUS.match(path):
        return ""
    if SIMILAR.match(path):
        n = _whole(request.GET.get("n"), 20)
        if n is None or n > LANE_MAX_ROWS:
            return f"the keyless lane answers similar with n at most {LANE_MAX_ROWS}"
        return ""
    if PATENTS.match(path):
        try:
            o = json.loads(request.GET.get("o") or "{}")
        except ValueError:
            return "the keyless lane needs o as JSON with a size"
        size = _whole(o.get("size")) if isinstance(o, dict) else None
        if size is None or size < 1 or size > LANE_MAX_ROWS:
            return f"the keyless lane answers /api/v1/patent/ with o.size from 1 to {LANE_MAX_ROWS}"
        return ""
    return "the keyless lane answers /api/v1/lapse/status/, /api/v1/lapse/similar and /api/v1/patent/ only"


_views = {}


def _plain_view(view_func):
    """The API's own view class without its key permission and its throttles (the lane's request carries no key)."""
    cls = getattr(view_func, "cls", None)
    if cls is None:
        return None
    if cls not in _views:
        _views[cls] = cls.as_view(permission_classes=[], throttle_classes=[], **(getattr(view_func, "initkwargs", None) or {}))
    return _views[cls]


def is_lane(request):
    return bool(getattr(request, MARK, False))


class KeylessLaneMiddleware:
    """The lane (see the module text): the last middleware, so every other one handles the request and its answer as usual;
    process_view swaps the view for the same view without its key permission and throttles."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.META.get(HEADER) != VALUE or request.META.get("REMOTE_ADDR", "") not in lane_from():
            return None
        why = why_not(request)
        if why:
            return _bad(why)
        view = _plain_view(view_func)
        if view is None:
            return _bad("the keyless lane answers the API's views only")
        setattr(request, MARK, True)
        return view(request, *view_args, **view_kwargs)
