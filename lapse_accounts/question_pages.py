"""Release AK's question pages (PatentRef 1.28.0), on the site's page template (base.html):

  GET /questions/          the index of the questions
  GET /questions/<slug>/   one question's page: the answer, the steps, an example request, what you get, the limits, the FAQ
                           (with its schema.org FAQPage markup) and the related pages

The pages come whole from the patentref clone's lapse.question_pages (LAPSE_REPO_DIR): the words from its questions/pages.json
(marketing's drafts of 2026-11-30, facts checked), escaped there; this module serves them. No key, no script: the pages are
text and links. The Content-Security-Policy allows the page's one inline style by its SHA-256 (triage_page.csp_for), as on the
filing pages; the JSON-LD blocks are data, never run.
"""
import os
import sys
import threading

from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe

from API.lapse_group import repo_dir
from lapse_accounts import previews, public
from lapse_accounts.triage_page import csp_for

PAGE_CACHE = "public, max-age=300"
_local = threading.local()


def pages_module():
    """lapse.question_pages from the patentref clone; None when it is not importable."""
    mod = getattr(_local, "mod", None)
    if mod is not None:
        return mod
    try:
        import lapse.question_pages as mod
    except ImportError:
        d = repo_dir()
        if d and d not in sys.path and os.path.isdir(d):
            sys.path.insert(0, d)
        try:
            import lapse.question_pages as mod
        except ImportError:
            return None
    _local.mod = mod
    return mod


def links():
    """(path, heading) of each question's page, for the home page's list; [] when the clone has no question pages."""
    mod = pages_module()
    try:
        return [(p["path"], p["h1"]) for p in mod.links()] if mod else []
    except Exception:  # noqa: BLE001 - the home page never fails on its question list
        return []


def _render(request, page, status=200):
    from lapse_accounts.views import _data_version   # here, not at the top: views imports public, which this imports

    version, as_of = _data_version()
    ctx = {"data_version": version, "as_of": as_of, "footer_lines": public.footer_lines(), "page": page,
           "preview": previews.site_page(page["title"], page["description"], page["path"])}
    html = render_to_string("lapse_accounts/question.html", ctx, request=request)
    resp = HttpResponse(html, status=status, content_type="text/html; charset=utf-8")
    resp["Content-Security-Policy"] = csp_for(html)
    resp["Cache-Control"] = PAGE_CACHE
    resp["Content-Language"] = page["lang"]
    return resp


def _unavailable():
    resp = HttpResponse("The question pages are not available on this server.\n", status=503, content_type="text/plain; charset=utf-8")
    resp["Cache-Control"] = "no-store"
    return resp


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def index(request):
    mod = pages_module()
    if mod is None:
        return _unavailable()
    return _render(request, mod.render_index())


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def page(request, slug):
    from API.lapse_views import _record_page_error

    mod = pages_module()
    if mod is None:
        return _unavailable()
    pg = mod.render_page(slug)
    if pg is None:
        return _record_page_error(404, "Not found", "PatentRef has no question page at this address.", "/questions/",
                                  "All questions")
    return _render(request, pg)
