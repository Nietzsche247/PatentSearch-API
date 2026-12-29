"""Release AD's site pages (PatentRef 1.22.0), on the site's page template (base.html):

  GET /agents/   the page for agents, from the Agents artboard of the re-skin canvas (2026-11-05) with the coordinator's
                 changes: what an agent can get, the MCP server patentref-mcp (a local stdio package from PyPI, listed in the
                 MCP Registry as io.github.patentref/patentref-mcp; there is no hosted MCP endpoint), its install lines for
                 four clients, its tools with their endpoints, the key rule and the limits, and the machine-readable files.
                 The install lines and the smoke test are word for word from the patentref-mcp README on PyPI (0.4.0's, which
                 0.5.0 keeps; copies are in lapse_accounts/tests/fixtures/, which the tests read back). The tools table (release
                 AH): the 19 tools of patentref-mcp 0.5.0 with the endpoint each one calls, in 12 rows (the eight rules tools
                 share one); the rows release AD took from the 0.4.0 README stand as they were, and the four S1-D tools
                 (experimental, live in the API since release AG2 on 2026-11-23, in patentref-mcp from 0.5.0) follow the brief.
                 The page names no PyPI release of its own (it links the project page), so it reads true whether 0.5.0 is on
                 PyPI yet or not. The data version, the as-of date, the text data
                 version and the structure version are read when the page is made, never typed in; the limits are the Free
                 plan's.
  GET /p/        the record page's address without a patent number: a temporary redirect (302) to the docs. It answered 404.
  GET /p/?n=     release AK (1.28.0): the patent number box in the header of every page (_lookup.html, base.html) sends its
                 entry here: a patent number, written with or without a US prefix, commas, spaces, dots, hyphens or a kind
                 code (10,000,364, US 10000364 B2, D912345, RE49000), answers a temporary redirect (302) to its record page,
                 /p/<patent_id>/; anything else answers 400 with a plain message and the box again. Nothing is looked up:
                 the record page itself answers 404 for a number the data does not hold.

The Agents page carries one inline style and one inline script (the client tabs and the copy button); its
Content-Security-Policy allows those two by their SHA-256, as on the triage page (triage_page.csp_for), and nothing from
elsewhere. Without the script every install block is shown, each under its client's name.

Release AK (PatentRef 1.28.0) brings the page to patentref-mcp 0.6.0 (on PyPI since 2026-11-28): the Run block is the 0.6.0
README's, word for word (its new last line starts plan mode), an install panel for plan mode (the README's Claude Desktop
config with "PATENTREF_MCP_MODE": "plan" added to env, as the README says), a section on the two modes (the 19 tools by
default; with PATENTREF_MCP_MODE=plan, search_api and run_plan, a bounded plan of GET requests that the server itself sends:
the plan is data, nothing in it runs), the tokens a session costs with the method the 0.6.0 README gives, and its note on the
Code Mode clients (Cloudflare's Code Mode SDK and goose). The release it names is MCP_RELEASE; the kit refuses a deploy while
PyPI's newest patentref-mcp is another release, so the page never names an older release as the newest.

Release AM (PatentRef 1.30.0) brings the page to patentref-mcp 0.6.1 (on PyPI since 2026-12-02; its README keeps 0.6.0's Run
block and configs word for word): the release the page names and its plan mode sentence say 0.6.1, the token table is the 0.6.1
README's (4,955 tokens a session in the default mode and 623 in plan mode, where 0.6.0's plan mode cost 599), and the two plan
mode tools carry the limits 0.6.1's descriptions give (30,000 characters of a search_api answer; 40,000 characters and 120
seconds of a plan). The page no longer names 0.6.0.

Release AO (PatentRef 1.32.0) adds the hosted endpoint: PatentRef runs patentref-mcp 0.7.0 in hosted mode at
https://patentref.io/mcp (the unit patentref-mcp.service, ops/mcp/ in the patentref repo). The section "Connect by URL" gives
the URL, the key header (X-Api-Key, or Authorization: Bearer and the key), the tools that answer without a key and the
numbers of the keyless allowance, read when the page is made from the hosted server's own config file
(settings.LAPSE_MCP_HOSTED_CONFIG; never typed here: the page leaves the numbers out when the file cannot be read), and
the line that adds it to Claude Code. MCP_RELEASE becomes 0.7.0, the release the hosted endpoint runs; the local install
lines, the tools and plan mode are those of 0.6.1 and 0.7.0 alike, so PYPI_RELEASES names both: the kit refuses a deploy
while PyPI's newest patentref-mcp is neither (0.7.0 goes to PyPI on Aaron's go, before or after this release). The token
table gains 0.7.0's rows (the default mode and the hosted endpoint, measured 2026-12-12).

Release AP (PatentRef 1.34.0) moves the hosted endpoint to patentref-mcp 0.7.1, where search_disclosures reaches the registry
(0.7.0 sent it to the API's address on the box, which answers /registry/ 404). 0.7.1 has 0.7.0's tools, descriptions,
instructions and local install lines, so MCP_RELEASE becomes 0.7.1, PYPI_RELEASES names 0.7.0 and 0.7.1 (the kit deploys this
page, moves the hosted server, and only then puts 0.7.1 on PyPI), and the token rows stay 0.7.0's measurements.
"""
import json
import os
import re
import unicodedata

from django.http import HttpResponse, HttpResponseRedirect
from django.template.loader import render_to_string
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe

from lapse_accounts import previews, public
from lapse_accounts.triage_page import csp_for

SITE = "https://patentref.io"
PAGE_CACHE = "public, max-age=300"
PYPI_URL = "https://pypi.org/project/patentref-mcp/"   # release AH: the project page, which shows the newest release
REGISTRY_NAME = "io.github.patentref/patentref-mcp"
REGISTRY_LISTED = "2026-11-05"   # the day the MCP Registry began to list the server (0.4.0's publishedAt, 2026-11-05T20:00:57Z)
MCP_LICENSE = "MIT"              # PyPI's license_expression for 0.4.0, 0.4.1 and 0.5.0
TOOLS_COUNT = 19                 # the tools of patentref-mcp 0.5.0, 0.6.0 and 0.6.1 in the default mode (15 in 0.4.0 and 0.4.1)
S1D_TOOLS_FROM = "0.5.0"         # the release of patentref-mcp that adds the four S1-D tools
MCP_RELEASE = "0.7.1"            # release AP: the release of patentref-mcp the hosted endpoint runs, the newest this page describes
PYPI_RELEASES = ("0.7.0", "0.7.1")   # release AP: PyPI's newest patentref-mcp may be either while this page is served (their
                                     # local install lines, tools and plan mode are the same); the kit refuses any other
HOSTED_URL = "https://patentref.io/mcp"
HOSTED_CLAUDE_CODE = 'claude mcp add --transport http patentref https://patentref.io/mcp --header "X-Api-Key: YOUR_KEY"'
HOSTED_KEYLESS_TOOLS = ("check_patent_status", "similar_patents", "search_patents")   # the tools hosted mode may answer keyless
PLAN_FROM = "0.6.0"              # the release of patentref-mcp that adds plan mode (release AM: the page names MCP_RELEASE, not this)

# The README's lines, word for word (its Run block and its Claude Desktop config). The Claude Code and Cursor blocks follow
# each client's own documented form with the same command and the same environment variable.
RUN_BLOCK = ("pip install patentref-mcp\n"
             "export PATENTREF_API_KEY=...        # a key from https://patentref.io/api/v1/meta/signup/\n"
             "patentref-mcp                       # stdio, what most MCP clients start\n"
             "patentref-mcp --http --port 8787    # streamable HTTP at http://127.0.0.1:8787/mcp\n"
             "PATENTREF_MCP_MODE=plan patentref-mcp    # plan mode: search_api and run_plan in place of the 19 tools")
CONFIG_JSON = '{"mcpServers": {"patentref": {"command": "patentref-mcp", "env": {"PATENTREF_API_KEY": "..."}}}}'
# release AK: the README's Claude Desktop config with the line it adds for plan mode (Add "PATENTREF_MCP_MODE": "plan" to env)
PLAN_CONFIG_JSON = '{"mcpServers": {"patentref": {"command": "patentref-mcp", "env": {"PATENTREF_API_KEY": "...", "PATENTREF_MCP_MODE": "plan"}}}}'
INSTALL = (
    ("ag-claude-desktop", "Claude Desktop", "pip install patentref-mcp\n\n# claude_desktop_config.json\n" + CONFIG_JSON),
    ("ag-claude-code", "Claude Code", "pip install patentref-mcp\nclaude mcp add patentref -e PATENTREF_API_KEY=... -- patentref-mcp"),
    ("ag-cursor", "Cursor", "pip install patentref-mcp\n\n# .cursor/mcp.json\n" + CONFIG_JSON),
    ("ag-stdio", "Generic stdio", RUN_BLOCK),
    ("ag-plan", "Plan mode", "pip install patentref-mcp\n\n# claude_desktop_config.json, plan mode\n" + PLAN_CONFIG_JSON),
)
SMOKE = "python -m patentref_mcp.smoke 10000364"

# The tools of patentref-mcp: the call, the endpoint and a description. The rows of the 0.4.0 tools are word for word as the
# Tools section of its README printed them (release AD), in its order; release AH puts the four S1-D tools of 0.5.0 after the
# brief (their calls and endpoints as patentref-mcp 0.5.0 sends them; the 0.5.0 README prints no endpoint and no short line).
S1D_TOOLS = (
    ("get_patent_units(patent_id, types)", "GET /api/v1/structure/units/<patent_id>/",
     "the parts a patent's claims name and the problem it states, each with a locator into the text (experimental)"),
    ("get_same_part_links(patent_id, size, after)", "GET /api/v1/structure/relations/<patent_id>/",
     "the patents whose claims name the same parts, ranked, a page at a time (experimental)"),
    ("locate_text(patent_id, field, sequence, start, end)", "GET /api/v1/structure/locate/",
     "the text at one locator, up to 2,000 characters (experimental)"),
    ("search_units(q, f, s, size, after)", "GET /api/v1/structure/units/",
     "units across patents in the PatentsView grammar, by patent number or by part (experimental)"),
)
TOOLS = (
    ("get_claim_tree(patent_id)", "GET /api/v1/structure/claims/<patent_id>/",
     "one patent's claims as a tree, from the claim text as the USPTO published it; every part carries start and end offsets into its claim's text"),
    ("get_patent_brief(patent_id, max_tokens)", "GET /api/v1/structure/brief/<patent_id>/",
     "one patent in a fixed order, cut to fit max_tokens (300 to 32000, default 2000), each independent claim as its elements with their offsets"),
) + S1D_TOOLS + (
    ("check_patent_status(patent_id)", "GET /api/v1/lapse/status/<patent_id>/",
     "the status record of one patent, with its basis, as-of date and data version"),
    ("search_patents(q, f, s, size, after)", "GET /api/v1/patent/", "the PatentSearch v1 query grammar"),
    ("similar_patents(text, n)", "GET /api/v1/lapse/similar", "the US patents nearest to a title and abstract"),
    ("build_facts()", "GET /api/v1/meta/", "the data version and as-of date in service"),
    ("search_disclosures(q)", "GET /registry/search", "public records of the PatentRef registry"),
    ("rep_required, fee_schedule, route_windows, pph_routes, ai_use_statement_required, grace_period, rules_changelog, rules_index",
     "GET /api/v1/rules/", "rows of patent office rules, each with its source URL and a verbatim quote"),
)

# Release AK: plan mode's two tools (their calls as patentref-mcp lists them, and what each one reaches), the tokens a session
# costs (the README's table: the tools/list answer plus the server's instructions, cl100k_base), and the method. Release AM:
# the 0.6.1 README's table and method, and the limits 0.6.1's two tool descriptions name.
PLAN_TOOLS = (
    ("search_api(query, limit)", "https://patentref.io/openapi.json (no key)",
     "finds operations in this API's OpenAPI file and gives each one's method, path, summary, typed parameters and the shape of its answer, a few at a time, never the whole file, and an answer stops at 30,000 characters; it reads a copy kept in the user's cache folder for a day"),
    ("run_plan(steps)", "GET paths under /api/v1/ (key)",
     "sends a plan of up to 20 steps, in order, each one GET request to a path search_api gave, following up to 5 pages; the server sends the requests itself with the key in X-Api-Key, never to another host, and returns each step's status, rows cut to the fields asked for, the next cursor or the API's error; a 403 or 429 stops the plan, as do 40,000 characters of answer and 120 seconds; the plan is data and runs no code"),
)
TOKENS = (   # (what, tools/list, instructions, per session), tiktoken 0.14.0, cl100k_base, the 0.7.0 README (0.7.0 measured 2026-12-12, 0.6.1 2026-12-01, 0.5.0 2026-11-28)
    ("patentref-mcp 0.5.0, 19 tools", "7,129", "423", "7,552"),
    ("patentref-mcp 0.6.1, default mode, 19 tools", "4,756", "199", "4,955"),
    ("patentref-mcp 0.7.0, default mode, 19 tools", "4,756", "212", "4,968"),
    ("patentref-mcp 0.7.0 at https://patentref.io/mcp, 19 tools", "4,882", "273", "5,155"),
    ("patentref-mcp 0.6.1 and 0.7.0, plan mode, 2 tools", "436", "187", "623"),
)
TOKEN_METHOD = ("Measured on 2026-12-12 (0.6.1 on 2026-12-01, 0.5.0 on 2026-11-28) with tiktoken 0.14.0 and its cl100k_base encoding, as "
                "the patentref-mcp 0.7.0 README gives it: the server started over stdio with no key, as an MCP client starts it (MCP "
                "Python SDK 1.30.0; the hosted endpoint's list from a server built in hosted mode), the tools listed, each tool dumped with model_dump(mode=\"json\", exclude_none=True), and the tools/list JSON (compact, "
                "json.dumps with separators \",\" and \":\") and the instructions string counted. Other tokenizers count "
                "differently, so read the numbers as a comparison.")
# the README's note on Code Mode clients, in short (both are in the section "Code Mode clients" of the 0.6.0 and 0.6.1 READMEs)
CODE_MODE = ("Clients that call an API through its OpenAPI file can use PatentRef's at https://patentref.io/openapi.json (no key "
             "needed to read it; requests take the key in X-Api-Key). Cloudflare's Code Mode SDK (the npm package "
             "@cloudflare/codemode) builds its tools from it with openApiMcpServer; its request callback is where to allow only GET "
             "requests under /api/v1/ to https://patentref.io and add the key from a Worker secret. goose reads the file through "
             "plan mode: patentref-mcp as a command-line extension with PATENTREF_MCP_MODE=plan. The patentref-mcp README gives "
             "both setups in full.")

# The block after the tools (release AH; until then the coordinator's "Next" text of 2026-11-05, which said S1-D was not live
# yet, and it has been since release AG2 on 2026-11-23); the address is a mailto link.
S1D_TEXT = ("for each patent, the problem it states and the parts its claims name, each quoted with its place in the text, and "
            "the patents whose claims name the same parts. The four S1-D tools above call these endpoints, keyed and counted like "
            "the others, in the API since 2026-11-23. Tell us what your agent does with it at")
NEXT_MAIL = "hello@patentref.io"

# The files an agent can read without a key, each served by this site (the rail).
MACHINE_READABLE = ("/llms.txt", "/llms-full.txt", "/openapi.json", "/api/v1/meta/status.json", "/api/v1/meta/", "/changes.txt")


def _text_data_version():
    try:
        from API.search_sqlite import LapseSQLiteSearch

        return LapseSQLiteSearch.from_django_settings().text_data_version()
    except Exception:  # noqa: BLE001 - the page leaves the clause out
        return None


def _structure_version():
    try:
        from API import lapse_claimgraph

        return lapse_claimgraph.STRUCTURE_VERSION
    except Exception:  # noqa: BLE001 - claimgraph missing: the page leaves the clause out
        return None


_hosted_cache = {"sig": None, "numbers": None}


def hosted_allowance():
    """The numbers of the hosted endpoint's keyless allowance, read from its config file (settings.LAPSE_MCP_HOSTED_CONFIG,
    patentref-mcp's hosted.json): {per_address_day, per_session_day, per_platform_day, all_day, search_size_max,
    similar_n_max, platforms}, each a whole number (platforms: the names); None when the file is missing, unreadable or
    not as patentref-mcp reads it. Read again when the file changes."""
    from django.conf import settings

    path = str(getattr(settings, "LAPSE_MCP_HOSTED_CONFIG", "") or "")
    try:
        st = os.stat(path)
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if _hosted_cache["sig"] == sig:
        return _hosted_cache["numbers"]
    defaults = {"per_session_day": 5, "per_address_day": 5, "per_platform_day": 300, "all_day": 1000, "search_size_max": 10,
                "similar_n_max": 10}   # patentref-mcp 0.7.0's own defaults (hosted.DEFAULTS) for a number the file leaves out
    numbers = None
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        kl = {**defaults, **(raw.get("keyless") or {})}
        numbers = {k: kl[k] for k in defaults}
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in numbers.values()):
            numbers = None
        else:
            plats = raw.get("platforms", {"claude": [], "chatgpt": []})
            numbers["platforms"] = sorted(str(k) for k in plats) if isinstance(plats, dict) else []
            numbers = {k: (f"{v:,}" if isinstance(v, int) else v) for k, v in numbers.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        numbers = None
    _hosted_cache["sig"], _hosted_cache["numbers"] = sig, numbers
    return numbers


def agents_context():
    from lapse_accounts import metering
    from lapse_accounts.models import PLAN_FREE
    from lapse_accounts.views import _data_version   # here, not at the top: views imports public, which this imports

    version, as_of = _data_version()
    monthly, per_minute = metering.plan_limits(PLAN_FREE)
    return {"data_version": version, "as_of": as_of, "text_data_version": _text_data_version(),
            "structure_version": _structure_version(), "footer_lines": public.footer_lines(), "site": SITE,
            "monthly": f"{monthly:,}", "per_minute": per_minute, "install": INSTALL, "smoke": SMOKE, "tools": TOOLS,
            "s1d_text": S1D_TEXT, "next_mail": NEXT_MAIL, "machine_readable": MACHINE_READABLE, "pypi_url": PYPI_URL,
            "registry_name": REGISTRY_NAME, "registry_listed": REGISTRY_LISTED, "tools_count": TOOLS_COUNT,
            "s1d_tools_from": S1D_TOOLS_FROM, "mcp_license": MCP_LICENSE, "preview": previews.agents_page(),   # release AE: the link preview
            "mcp_release": MCP_RELEASE, "plan_from": PLAN_FROM, "plan_tools": PLAN_TOOLS, "tokens": TOKENS,   # release AK
            "token_method": TOKEN_METHOD, "code_mode": CODE_MODE,
            # release AO: the hosted endpoint
            "hosted_url": HOSTED_URL, "hosted_claude_code": HOSTED_CLAUDE_CODE, "hosted_keyless_tools": HOSTED_KEYLESS_TOOLS,
            "hosted": hosted_allowance()}


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def agents(request):
    html = render_to_string("lapse_accounts/agents.html", agents_context(), request=request)
    resp = HttpResponse(html, content_type="text/html; charset=utf-8")
    resp["Content-Security-Policy"] = csp_for(html)
    resp["Cache-Control"] = PAGE_CACHE
    return resp


# Release AK: the patent number box. An entry is read as the record pages read a number (API.lapse_views.normalize_pid) after
# these steps: NFKC (full-width digits), upper case, a leading U.S./US with an optional Pat. No. taken off, then spaces, commas,
# dots and hyphens; a kind code at the end (B1, B2, A, E, S1, P2, H, C1 and the like) is taken off when what is left is a number.
LOOKUP_MAX = 40
LOOKUP_PREFIX = re.compile(r"^(?:U\.?\s*S\.?\s*(?:A\.?\s*)?)?(?:PAT(?:ENT)?\.?\s*)?(?:(?:NO|NR)\.?\s*|NUMBER\s*|#\s*)?")
LOOKUP_KIND = re.compile(r"(?:A|B[1-3]?|C[1-9]|E[1-9]?|H[1-9]?|P[1-9]?|S[1-9]?)$")
LOOKUP_EMPTY = "Enter a US patent number, such as 10,000,364."
LOOKUP_NOT_A_NUMBER = ("That is not a US patent number. Enter one such as 10,000,364, US 10000364 B2, D912345 or RE49000; "
                       "application numbers and published applications are not taken.")


def lookup_id(raw):
    """The patent_id a box entry names (as /p/<patent_id> and every data path take it), else None."""
    from API.lapse_views import normalize_pid

    s = unicodedata.normalize("NFKC", raw or "").strip().upper()
    if not s or len(s) > LOOKUP_MAX:
        return None
    s = LOOKUP_PREFIX.sub("", s, count=1)
    s = re.sub(r"[\s,.\-]", "", s)
    if not re.fullmatch(r"[A-Z0-9]+", s):
        return None
    pid = normalize_pid(s)
    if pid:
        return pid
    m = LOOKUP_KIND.search(s)
    return normalize_pid(s[:m.start()]) if m and m.start() > 0 else None


def _lookup_refused(request, entered, message):
    from lapse_accounts.views import _data_version   # here, not at the top: views imports public, which this imports

    version, as_of = _data_version()
    html = render_to_string("lapse_accounts/lookup.html", {
        "data_version": version, "as_of": as_of, "footer_lines": public.footer_lines(),
        "lookup_value": (entered or "")[:LOOKUP_MAX], "lookup_error": message}, request=request)
    resp = HttpResponse(html, status=400, content_type="text/html; charset=utf-8")
    resp["Content-Security-Policy"] = csp_for(html)
    resp["Cache-Control"] = "no-store"
    resp["X-Robots-Tag"] = "noindex"
    return resp


@csrf_exempt   # a POST is refused (405) by the method rule below, never by a CSRF page
@require_safe
def record_index(request):
    """/p/ and /p without a patent number: a temporary redirect to the docs (it answered 404 until release AD). Release AK: with
    ?n= (the patent number box), a redirect to the number's record page, or 400 with a plain message and the box again."""
    if "n" in request.GET:
        entered = request.GET.get("n", "")
        pid = lookup_id(entered)
        if pid is None:
            return _lookup_refused(request, entered, LOOKUP_EMPTY if not entered.strip() else LOOKUP_NOT_A_NUMBER)
        resp = HttpResponseRedirect(f"/p/{pid}/")
        resp["Cache-Control"] = PAGE_CACHE
        return resp
    resp = HttpResponseRedirect("/docs/")
    resp["Cache-Control"] = PAGE_CACHE
    return resp
