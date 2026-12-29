"""Release AK (PatentRef 1.28.0): the patent number box (/p/?n=), the question pages (/questions/), the home page's links to
them and to the migration guide's R section, and the Agents page's plan mode and token table (patentref-mcp 0.6.0; release AM: 0.6.1).

The question pages come whole from the patentref clone's lapse.question_pages (LAPSE_REPO_DIR); these tests read them through
the app as a browser does."""
import html
import json
import re
from pathlib import Path

import pytest
from django.conf import settings

from lapse_accounts import question_pages, site_pages
from lapse_accounts.triage_page import csp_for

REPO = Path(getattr(settings, "LAPSE_REPO_DIR", "/srv/lapse"))
BARRED = re.compile(r"\b(risk\w*|clear\w*|safe\w*|free to use|invalid\w*|valid\w*|scope\w*|breadth\w*|strength\w*|broad\w*|"
                    r"narrow\w*|infring\w*|no other|first)\b", re.I)
URL = re.compile(r"https?://[^\s\"'<>)]+")


def visible(h):
    t = re.sub(r"<script\b.*?</script>|<style\b.*?</style>", " ", h, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t)))


def questions_or_skip():
    if question_pages.pages_module() is None:
        pytest.skip("no patentref clone with lapse.question_pages at LAPSE_REPO_DIR")
    return question_pages.pages_module()


# ---------------------------------------------------------------- the box: how an entry is read

@pytest.mark.parametrize("entry, pid", [
    ("10000364", "10000364"), ("10,000,364", "10000364"), ("10 000 364", "10000364"), ("US10000364", "10000364"),
    ("US 10,000,364", "10000364"), ("us 10,000,364 b2", "10000364"), ("US-10000364-B2", "10000364"), ("U.S. 10,000,364", "10000364"),
    ("U.S. Pat. No. 10,000,364", "10000364"), ("Patent No. 10000364", "10000364"), ("10000364B1", "10000364"),
    ("0010905426", "10905426"), ("  10905426  ", "10905426"), ("１０９０５４２６", "10905426"),
    ("5,000,000 A", "5000000"), ("6,000,000 C1", "6000000"), ("D912,345", "D912345"), ("D912345S1", "D912345"),
    ("D0912345", "D912345"), ("USD912345S", "D912345"), ("RE49000", "RE49000"), ("RE49000E", "RE49000"), ("USRE49,000 E1", "RE49000"),
    ("PP12,345", "PP12345"), ("PP12345P3", "PP12345"), ("H2000", "H2000"), ("H2000H", "H2000"), ("T999001", "T999001"),
    ("10.000.364", "10000364"),
])
def test_an_entry_that_names_a_patent_goes_to_its_record_page(client, entry, pid):
    assert site_pages.lookup_id(entry) == pid
    r = client.get("/p/", {"n": entry})
    assert r.status_code == 302 and r["Location"] == f"/p/{pid}/" and r["Cache-Control"] == "public, max-age=300"


@pytest.mark.parametrize("entry", [
    "abc", "US", "B2", "2023/0123456 A1", "US20230123456A1", "20230123456", "17/123,456", "123456789", "10000364 and 9999999",
    "<script>alert(1)</script>", "1" * 41, "D", "RE", "PP", "10000364X9", "EP1234567", "WO2020123456",
])
def test_an_entry_that_is_not_a_patent_number_gets_a_plain_message(client, entry):
    assert site_pages.lookup_id(entry) is None
    r = client.get("/p/", {"n": entry})
    h = r.content.decode("utf-8")
    assert r.status_code == 400 and r["Cache-Control"] == "no-store" and r["X-Robots-Tag"] == "noindex"
    assert site_pages.LOOKUP_NOT_A_NUMBER in visible(h) and "<script>alert" not in h
    assert '<p class="pr-lookup-msg" id="pr-lookup-error" role="alert">' in h and '<meta name="robots" content="noindex">' in h
    box = h.split('<form class="pr-lookup"', 1)[1].split("</form>", 1)[0]
    assert 'aria-invalid="true" aria-describedby="pr-lookup-error"' in box
    assert f'value="{html.escape(entry[:site_pages.LOOKUP_MAX], quote=True)}"' in box   # the entry stays in the box, escaped
    assert "form-action 'self'" in r["Content-Security-Policy"] and r["Content-Security-Policy"] == csp_for(h)


def test_an_empty_entry_asks_for_a_number_and_no_entry_keeps_the_redirect_to_the_docs(client):
    for entry in ("", "   "):
        r = client.get("/p/", {"n": entry})
        assert r.status_code == 400 and site_pages.LOOKUP_EMPTY in visible(r.content.decode("utf-8"))
    for path in ("/p/", "/p"):
        r = client.get(path)
        assert r.status_code == 302 and r["Location"] == "/docs/"
    assert client.post("/p/", {"n": "10000364"}).status_code == 405 and client.head("/p/?n=10000364").status_code == 302


# ---------------------------------------------------------------- the box: the re-skin canvas's header box on every page

CANVAS_COPY = ("US patent number", "US patent number, e.g. 10905426", "Open")   # the canvas's label, placeholder and button


def box_of(h):
    head = h.split('<header class="pr-header">', 1)[1].split("</header>", 1)[0]
    assert head.count('<form class="pr-lookup"') == 1
    return head, head.split('<form class="pr-lookup"', 1)[1].split("</form>", 1)[0]


@pytest.mark.parametrize("path", ["/", "/agents/", "/try/", "/triage/", "/waitlist/", "/docs/legal/", "/questions/"])
def test_every_page_header_holds_the_box_after_the_provenance_line(client, path):
    if path == "/questions/":
        questions_or_skip()
    h = client.get(path).content.decode("utf-8")
    head, form = box_of(h)
    assert head.index('class="pr-name"') < head.index('class="pr-asof"') < head.index('<form class="pr-lookup"')   # the canvas's order
    assert ' action="/p/" method="get" role="search">' in form
    assert '<label class="pr-lookup-label" for="pr-lookup-n">US patent number</label>' in form
    assert ('<input id="pr-lookup-n" class="pr-lookup-input" name="n" type="text" placeholder="US patent number, e.g. 10905426" '
            'maxlength="40" autocomplete="off" spellcheck="false">') in form
    assert '<button class="pr-lookup-open" type="submit">Open</button>' in form
    assert h.count('id="pr-lookup-n"') == 1


def test_the_box_tokens_and_phone_order_are_the_canvas():
    css = (Path(site_pages.__file__).parent / "templates" / "lapse_accounts" / "_base.css").read_text(encoding="utf-8")
    for rule in (".pr-lookup { display: flex; margin-left: auto; flex: 1 1 260px; max-width: 360px; align-self: center; }",
                 ".pr-lookup-label { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }",
                 ".pr-lookup-input { flex: 1 1 auto; min-width: 0; font-family: var(--mono); font-variant-numeric: tabular-nums; font-size: 14px; "
                 "padding: 9px 12px; border: 1px solid var(--border); border-radius: 4px 0 0 4px; color: var(--fg); background: var(--bg); }",
                 ".pr-lookup-open { font: inherit; font-size: 14px; padding: 9px 14px; border: 1px solid var(--border); border-left: 0; "
                 "border-radius: 0 4px 4px 0; background: var(--surface); color: var(--fg); cursor: pointer; min-height: 44px; }"):
        assert rule in css, rule
    phone = css.split("@media (max-width: 719px) {", 1)[1].split("\n    }", 1)[0]
    assert ".pr-lookup { order: 1; flex: 1 1 100%; max-width: none; margin-left: 0; }" in phone and ".pr-asof { order: 2; font-size: 11px; }" in phone
    assert ".pr-lookup-input { padding: 9px 10px; }" in phone and ".pr-lookup-open { padding: 9px 12px; }" in phone
    assert not re.search(r"#[0-9a-fA-F]{3,6}\b", css.split("release AK: the patent number box", 1)[1])   # tokens only, no colour of its own
    for text in CANVAS_COPY + (site_pages.LOOKUP_EMPTY, site_pages.LOOKUP_NOT_A_NUMBER):
        assert not BARRED.findall(URL.sub(" ", text)) and "\u2014" not in text and "\u2013" not in text, text


def test_the_policy_lets_the_box_send_on_every_page_with_one():
    assert "form-action 'self'" in csp_for("<p></p>") and "form-action 'none'" not in csp_for("<p></p>")


# ---------------------------------------------------------------- the home page's links

def test_the_home_page_links_the_questions_and_the_r_section(client):
    mod = questions_or_skip()
    h = client.get("/").content.decode("utf-8")
    # the R sample is the canvas's (the development version's base URL option, scheme and host as the package reads it), and
    # under it the link to the R section of the migration page, which names the option and PATENTSVIEW_BASE_URL (release AJ)
    assert '<a href="/docs/migration.html#r-package">Use the patentsview R package</a>' in h
    assert 'options(patentsview.base_url = "https://patentref.io")' in h
    assert "The base URL setting is in the development version of the package:" in visible(h)
    assert '<a href="/questions/">All questions</a>' in h
    for q in mod.links():
        assert f'<a href="{q["path"]}">{html.escape(q["h1"], quote=True)}</a>' in h, q


# ---------------------------------------------------------------- the question pages

def test_the_question_index_and_pages_answer_with_their_markup(client):
    mod = questions_or_skip()
    r = client.get("/questions/")
    assert r.status_code == 200 and r["Cache-Control"] == "public, max-age=300" and r["Content-Language"] == "en"
    h = r.content.decode("utf-8")
    assert r["Content-Security-Policy"] == csp_for(h) and "script-src 'none'" in r["Content-Security-Policy"]
    assert '<link rel="canonical" href="https://patentref.io/questions/">' in h and "<title>Questions about PatentRef | PatentRef</title>" in h
    for slug in mod.slugs():
        assert f'href="/questions/{slug}/"' in h, slug
        r2 = client.get(f"/questions/{slug}/")
        assert r2.status_code == 200, slug
        h2 = r2.content.decode("utf-8")
        assert f'<link rel="canonical" href="https://patentref.io/questions/{slug}/">' in h2 and h2.count("<h1") == 1
        assert r2["Content-Security-Policy"] == csp_for(h2)
        blocks = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', h2, re.S)]
        faq = [b for b in blocks if b.get("@type") == "FAQPage"]
        assert len(faq) == 1 and len(faq[0]["mainEntity"]) >= 3 and all(q["@type"] == "Question" and q["acceptedAnswer"]["text"] for q in faq[0]["mainEntity"])
        assert any(b.get("@type") == "BreadcrumbList" for b in blocks)
        assert f'property="og:url" content="https://patentref.io/questions/{slug}/"' in h2   # the link preview
        v = visible(h2)
        assert not BARRED.findall(URL.sub(" ", v)) and "—" not in v and "–" not in v, slug
    assert client.get("/questions/no-such-question/").status_code == 404
    assert client.post("/questions/").status_code == 405


def test_the_question_pages_are_on_their_routes():
    from django.urls import resolve

    assert resolve("/questions/").url_name == "questions" and resolve("/questions/patent-claim-tree/").url_name == "question"
    assert resolve("/questions/patent-claim-tree").url_name == "question"


# ---------------------------------------------------------------- the record page: its number in the header's box

def test_the_record_page_holds_its_number_in_the_box():
    t = (Path(site_pages.__file__).parent / "templates" / "lapse_accounts" / "record.html").read_text(encoding="utf-8")
    assert "_lookup" not in t   # the box comes from base.html's header, nowhere else on the page
    views = (Path(site_pages.__file__).parent.parent / "API" / "lapse_views.py").read_text(encoding="utf-8")
    assert '"lookup_value": pid,' in views
    from django.template.loader import render_to_string

    h = render_to_string("lapse_accounts/_lookup.html", {"lookup_value": "12514139"})
    assert 'placeholder="US patent number, e.g. 10905426" value="12514139" maxlength="40"' in h


# ---------------------------------------------------------------- the Agents page: plan mode and the tokens

def test_the_agents_page_names_0_7_0_its_plan_mode_and_the_tokens(client):
    # release AM: patentref-mcp 0.6.1 where the page named 0.6.0 (0.6.0's plan mode cost 599 tokens, 0.6.1's 623); release AO:
    # 0.7.0, the release the hosted endpoint runs; the plan mode sentence names the release that brought it (0.6.0), and the
    # registry line no PyPI release (PyPI's newest may be 0.6.1 or 0.7.0 while the page is served); release AP: 0.7.1, and
    # PyPI's newest may be 0.7.0 or 0.7.1
    r = client.get("/agents/")
    h = r.content.decode("utf-8")
    v = visible(h)
    assert site_pages.MCP_RELEASE == "0.7.1" and site_pages.PLAN_FROM == "0.6.0" and site_pages.PYPI_RELEASES == ("0.7.0", "0.7.1")
    assert "599" not in v and "patentref-mcp (from 0.6.0) has two modes." in v and "PyPI patentref-mcp · MIT" in v
    assert re.search(r'<h2 id="ag-plan-h">Plan mode</h2>', h) and "PATENTREF_MCP_MODE=plan" in v
    rows = re.findall(r'<tr><th scope="row">([^<]+)</th><td class="num">([^<]+)</td><td class="num">([^<]+)</td><td class="num">([^<]+)</td></tr>', h)
    assert rows == [("patentref-mcp 0.5.0, 19 tools", "7,129", "423", "7,552"), ("patentref-mcp 0.6.1, default mode, 19 tools", "4,756", "199", "4,955"),
                    ("patentref-mcp 0.7.0, default mode, 19 tools", "4,756", "212", "4,968"),
                    ("patentref-mcp 0.7.0 at https://patentref.io/mcp, 19 tools", "4,882", "273", "5,155"),
                    ("patentref-mcp 0.6.1 and 0.7.0, plan mode, 2 tools", "436", "187", "623")]   # release AO: 0.7.0's rows (its README)
    for _, a, b, c in rows:
        assert int(a.replace(",", "")) + int(b.replace(",", "")) == int(c.replace(",", ""))
    assert "tiktoken 0.14.0 and its cl100k_base encoding" in v and "read the numbers as a comparison" in v and "Measured on 2026-12-12" in v
    plan = h.split('<h2 id="ag-plan-h">', 1)[1].split("</section>", 1)[0]
    assert "search_api(query, limit)" in plan and "run_plan(steps)" in plan and "runs no code" in plan
    assert "an answer stops at 30,000 characters" in plan and "as do 40,000 characters of answer and 120 seconds" in plan   # release AM: 0.6.1's limits
    assert "code execution" not in v.lower() and "executes" not in v.lower()
    assert "Cloudflare's Code Mode SDK" in v and "goose" in v and "@cloudflare/codemode" in v
    named = re.findall(r'<(?:section|div)[^>]*?(?:aria-labelledby="([^"]+)"|aria-label="([^"]+)")', h)
    keys = [a or "label:" + b for a, b in named]
    assert len(keys) == len(set(keys)) and "label:Tokens per session table" in keys and "label:Plan mode tools table" in keys
    for text in [d for _, _, d in site_pages.PLAN_TOOLS] + [site_pages.TOKEN_METHOD, site_pages.CODE_MODE]:
        assert not BARRED.findall(URL.sub(" ", text)) and "—" not in text, text
