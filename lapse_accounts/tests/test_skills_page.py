"""Wave 19 (checklist gate 14.3): the skills page at /skills/ (lapse_accounts/skills_page.py, templates/lapse_accounts/skills.html)
and its link from the Agents page's rail.

  python -m pytest lapse_accounts/tests/test_skills_page.py -q -p no:django
"""
import re
from html.parser import HTMLParser

from django.urls import resolve

from lapse_accounts import metering, skills_page, triage_page
from lapse_accounts.models import PLAN_FREE

# The words the coordinator bars from the site's copy (release AD's list, as test_site_pages.py has it): whole words, any case,
# with their endings.
AD_WORDS = re.compile(r"\b(risk\w*|clear\w*|safe\w*|free to use|invalid\w*|valid\w*|scope\w*|breadth\w*|strength\w*|broad\w*|"
                      r"narrow\w*|infring\w*|no other|first)\b", re.I)


class Visible(HTMLParser):
    """The text a reader is given: text outside script and style, and the aria-label, title, alt and meta description."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style"):
            self.skip += 1
        for k in ("aria-label", "title", "alt"):
            if a.get(k):
                self.out.append(" " + a[k] + " ")
        if tag == "meta" and a.get("name") == "description":
            self.out.append(" " + (a.get("content") or "") + " ")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def visible(h):
    v = Visible()
    v.feed(h)
    v.close()
    return re.sub(r"\s+", " ", "".join(v.out))


def main_of(h):
    return h.split('<main class="pr-main" id="main">', 1)[1].split("</main>", 1)[0]


def test_the_skills_page_answers_with_its_own_policy(client):
    r = client.get("/skills/")
    h = r.content.decode("utf-8")
    assert r.status_code == 200 and r["Content-Type"] == "text/html; charset=utf-8" and r["Cache-Control"] == "public, max-age=300"
    assert r["Content-Security-Policy"] == triage_page.csp_for(h)
    csp = r["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "style-src 'sha256-" in csp and "unsafe" not in csp
    assert h.count("<style>") == 1 and "<script" not in h.split("</header>", 1)[1] and " style=" not in h and " on" + "click=" not in h
    assert client.get("/skills").status_code == 200
    assert client.post("/skills/").status_code == 405
    assert resolve("/skills/").func is skills_page.page and resolve("/skills").func is skills_page.page
    # the page skeleton every page has: the header with the lockup, the provenance line and the number box; the footer
    assert '<header class="pr-header">' in h and '<a class="pr-name" href="/" aria-label="PatentRef home"><svg class="pr-lockup"' in h
    assert '<html lang="en"' in h and '<footer class="pr-footer">' in h


def test_title_description_canonical_and_link_preview(client):
    h = client.get("/skills/").content.decode("utf-8")
    assert "<title>Skills: free agent skills for US patent data | PatentRef</title>" in h
    assert f'<meta name="description" content="{skills_page.DESCRIPTION}">' in h
    assert '<link rel="canonical" href="https://patentref.io/skills/">' in h
    assert '<meta property="og:url" content="https://patentref.io/skills/">' in h
    assert f'<meta property="og:title" content="{skills_page.TITLE}">' in h


def test_each_skill_with_its_source_license_and_version(client):
    h = client.get("/skills/").content.decode("utf-8")
    main = main_of(h)
    assert len(skills_page.SKILLS) >= 1
    for s in skills_page.SKILLS:
        assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", s["name"]) and len(s["name"]) <= 64   # the Agent Skills name rule
        assert s["source"] == f"https://github.com/patentref/patentref-skills/tree/main/skills/{s['name']}"
        assert f'<h3 id="{s["name"]}">{s["name"]}</h3>' in main
        assert f'<a href="{s["source"]}">{s["source"]}</a>' in main
        assert f"<dd>{s['license']}; the patent data it fetches is CC BY 4.0</dd>" in main and f"<dd>{s['version']}</dd>" in main
        assert s["summary"] in visible(main)
    assert main.count('<li class="sk-skill">') == len(skills_page.SKILLS)
    assert f'<a href="{skills_page.REPO}">repository</a>' in main
    # release AS: the public repository went out under MIT (2026-12-23, commit 25a182d; Aaron's SKILLS LICENSE MIT of Dec 17), so
    # every skill the page lists says MIT, and the page links the repository itself
    assert skills_page.REPO == "https://github.com/patentref/patentref-skills"
    assert [s["license"] for s in skills_page.SKILLS] == ["MIT"] * len(skills_page.SKILLS) and "GPL" not in main
    assert [(s["name"], s["version"]) for s in skills_page.SKILLS] == [("patentref-patent-data", "0.1.0")]
    assert f"<code>{skills_page.MARKETPLACE_ADD}\n{skills_page.PLUGIN_INSTALL}</code>" in main


def test_who_makes_the_skills_and_the_free_plan_read_when_the_page_is_made(client):
    v = visible(main_of(client.get("/skills/").content.decode("utf-8")))
    monthly, per_minute = metering.plan_limits(PLAN_FREE)
    assert ("PatentRef makes these skills. They are free and use PatentRef's own API at https://patentref.io/api/v1/ . Every data "
            f"request needs a key: a free key allows {monthly:,} requests a month and {per_minute} a minute.").replace(" .", ".") in v.replace(" .", ".")
    assert "Each one is free, names PatentRef as its maker and its data source, and calls PatentRef's own API with your key." in v
    assert "Nothing PatentRef returns is a legal conclusion" in v


def test_the_words_of_the_page(client):
    h = client.get("/skills/").content.decode("utf-8")
    v = visible(main_of(h)) + " " + skills_page.DESCRIPTION + " " + skills_page.TITLE
    assert not AD_WORDS.search(v), AD_WORDS.search(v).group(0)
    assert all(ord(c) < 127 for c in v), [c for c in v if ord(c) >= 127][:5]   # no dash, no emoji, plain ASCII
    template = (skills_page.__file__.rsplit("skills_page.py", 1)[0] + "templates/lapse_accounts/skills.html")
    with open(template, encoding="utf-8") as fh:
        t = fh.read()
    assert all(ord(c) < 127 for c in t) and not re.search(r"#[0-9a-fA-F]{3,6}\b", t.split("{% block css %}", 1)[1].split("{% endblock %}", 1)[0])


def test_the_agents_page_links_the_skills_page_from_its_rail(client):
    h = client.get("/agents/").content.decode("utf-8")
    rail = h.split('<div class="ag-rail">', 1)[1].split('<div class="ag-trust">', 1)[0]
    assert '<h2 id="ag-skills-h">Agent skills</h2>' in rail and '<a href="/skills/">/skills/</a>' in rail
