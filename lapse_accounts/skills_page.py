"""Wave 19 (checklist gate 14.3, public skills): the skills page, on the site's page template (base.html):

  GET /skills/   each free agent skill PatentRef publishes: its name, what it does, its source (its folder in the public
                 repository github.com/patentref/patentref-skills, gate 14.2), its license and version, how to add it to
                 Claude Code or another agent, and who makes it (PatentRef, free, PatentRef's own API) with the Free plan's
                 limits, read when the page is made (metering.plan_limits), never typed in.

The skills are SKILLS below, one entry for each skill folder of the public repository; the page names no skill that the
repository does not hold, and each entry's version is the version of the repository's plugin manifest that ships it
(.claude-plugin/plugin.json). The page carries one inline style (the template's) and no script; its Content-Security-Policy
allows the style by its SHA-256 (triage_page.csp_for), as on the Agents page. The Agents page links here from its rail.
"""
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe

from lapse_accounts import previews, public
from lapse_accounts.triage_page import csp_for

SITE = "https://patentref.io"
PAGE_CACHE = "public, max-age=300"
REPO = "https://github.com/patentref/patentref-skills"
TITLE = "Skills: free agent skills for US patent data"
# the page's meta description, word for word (templates/lapse_accounts/skills.html writes it from here; the link preview too)
DESCRIPTION = ("Free agent skills from PatentRef for US patent data, each with its source on GitHub: what each skill does, its "
               "license, and how to add it to Claude Code or another agent.")
SKILLS = (
    {"name": "patentref-patent-data",
     "summary": ("Looks up granted US patents, claim trees, and expiry and maintenance-fee status through the PatentRef API, and "
                 "moves code written for the PatentsView API to PatentRef by changing the host and the key."),
     "source": REPO + "/tree/main/skills/patentref-patent-data",
     "license": "GPL-3.0",
     "version": "0.1.0"},
)
MARKETPLACE_ADD = "/plugin marketplace add patentref/patentref-skills"
PLUGIN_INSTALL = "/plugin install patentref@patentref-skills"


def skills_context():
    from lapse_accounts import metering
    from lapse_accounts.models import PLAN_FREE
    from lapse_accounts.views import _data_version   # here, not at the top: views imports public, which this imports

    version, as_of = _data_version()
    monthly, per_minute = metering.plan_limits(PLAN_FREE)
    return {"data_version": version, "as_of": as_of, "footer_lines": public.footer_lines(), "site": SITE, "repo": REPO,
            "skills": SKILLS, "monthly": f"{monthly:,}", "per_minute": per_minute, "marketplace_add": MARKETPLACE_ADD,
            "plugin_install": PLUGIN_INSTALL, "description": DESCRIPTION,
            "preview": previews.site_page(TITLE, DESCRIPTION, "/skills/")}


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def page(request):
    html = render_to_string("lapse_accounts/skills.html", skills_context(), request=request)
    resp = HttpResponse(html, content_type="text/html; charset=utf-8")
    resp["Content-Security-Policy"] = csp_for(html)
    resp["Cache-Control"] = PAGE_CACHE
    return resp
