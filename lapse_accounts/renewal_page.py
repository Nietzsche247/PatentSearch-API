
"""The maintenance fee report's page (release AU): /renewal/ and /renewal/example/ on the site's page template (base.html).

  GET /renewal/          the page: a pasted list of up to 10 US patent numbers, sent from the browser with the visitor's own
                         key to POST /api/v1/renewal/ (API/lapse_renewal.py); the answer is drawn as one card per patent, with
                         the CSV and JSON downloads made in the browser from that one answer (no second request) and a print
                         layout.
  GET /renewal/example/  the same page with an example report already drawn: a fixed list (settings.LAPSE_RENEWAL_EXAMPLE, else
                         EXAMPLE) built by the same code as the API (lapse_renewal.build_report) on read, without a key and
                         without the daily count, kept per worker for the data version, the address and the day.

Every sentence the cards show comes in the report itself (rows[].display, windows[].dates_text, record_text, amount_text and
peers.text, written by the patentref clone's lapse.renewal): the server's template and the page's script place them as given,
so the two draw the same words. The key is held by the page while it is open and sent only to this site's /api/v1/
(connect-src 'self'); the form's fields have no names. Content-Security-Policy as on /triage/: the inline script and style by
their SHA-256.
"""
import json
import threading

from django.conf import settings
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe

from lapse_accounts import public
from lapse_accounts.triage_page import SITE, csp_for

# The example: six numbers of kinds and states the report shows apart (a fee paid in the grace period and a later fee not
# paid; a lapse; two patents in force with fees open or still to open; a term that ended; a design patent, which owes no
# fees and is not counted). Picked by the release AU builder from the fixtures of release AP and the triage example; the
# hand check of 100 patents on live data (January 7 to 13) confirms or replaces them.
EXAMPLE = ["9265192", "8696821", "11773614", "11649651", "6601255", "D500396"]
EXAMPLE_CACHE = "public, max-age=300"
_example = {"key": None, "body": None}
_example_lock = threading.Lock()


def example_list():
    return list(getattr(settings, "LAPSE_RENEWAL_EXAMPLE", None) or EXAMPLE)


def _ctx(**extra):
    from API import lapse_renewal
    from lapse_accounts.views import _data_version   # here, not at the top: views imports public, which this imports

    version, as_of = _data_version()
    lim = lapse_renewal.limits()
    R = lapse_renewal.renewal_module()
    notes = list(lapse_renewal.TOP_NOTES) + ([R.DAY_RULE] if R else [])
    ctx = {"data_version": version, "as_of": as_of, "footer_lines": public.footer_lines(), "site": SITE, "limits": lim,
           "price_line": lapse_renewal.price_line(), "notes": notes, "example": None, "problem": None}
    ctx.update(extra)
    return ctx


def render(request, ctx, status=200, cache="public, max-age=300"):
    html = render_to_string("lapse_accounts/renewal.html", ctx, request=request)
    resp = HttpResponse(html, status=status, content_type="text/html; charset=utf-8")
    resp["Content-Security-Policy"] = csp_for(html)
    resp["Cache-Control"] = cache
    return resp


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def page(request):
    return render(request, _ctx())


def example_report(request):
    """The example's answer for the data in service, built once per worker, data version, address and day; (body, None) or
    (None, why)."""
    from API import lapse_renewal
    from API.lapse_triage import Refusal
    from API.lapse_views import base_url
    from API.search import get_searcher

    ids = example_list()
    searcher = get_searcher()
    base = base_url(request)
    day = lapse_renewal.today()
    key = (searcher.data_version(), base, day, json.dumps(ids))
    with _example_lock:
        if _example["key"] == key:
            return _example["body"], None
    try:
        req = lapse_renewal.read_input({"patents": ids})
        body = lapse_renewal.build_report(searcher, req, base, day=day)
    except Refusal as e:
        return None, e.reason
    if lapse_renewal.wording_problems(lapse_renewal.own_words(body)):
        return None, "the example failed the wording check"
    with _example_lock:
        _example.update(key=key, body=body)
    return body, None


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def example(request):
    body, why = example_report(request)
    if body is None:
        return render(request, _ctx(problem="The example report cannot be built right now. Try again in a few minutes."), 503,
                      cache="no-store")
    return render(request, _ctx(example=body), cache=EXAMPLE_CACHE)
