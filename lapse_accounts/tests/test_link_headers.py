"""Release AL (PatentRef 1.29.0): the Link header of lapse_accounts/link_headers.py on the JSON and text answers of the app
(RFC 8288, the relations of RFC 8631), none on the HTML pages, and an answer's own Link kept."""
import json

import pytest
from django.conf import settings

from lapse_accounts import link_headers, public

ALL = ('</openapi.json>; rel="service-desc"; type="application/vnd.oai.openapi+json", '
       '</docs/>; rel="service-doc"; type="text/html", '
       '</llms.txt>; rel="describedby"; type="text/plain", '
       '</api/v1/meta/status/>; rel="status"; type="text/html"')


@pytest.fixture
def public_dir(tmp_path, monkeypatch):
    (tmp_path / "llms.txt").write_text("# PatentRef\n\n> test guide\n", encoding="utf-8")
    (tmp_path / "llms-full.txt").write_text("# PatentRef full\n", encoding="utf-8")
    (tmp_path / "openapi.json").write_text(json.dumps({"openapi": "3.1.0", "paths": {}}), encoding="utf-8")
    (tmp_path / "changes.txt").write_text("# PatentRef API changes\n", encoding="utf-8")
    lic = tmp_path / "LICENSES.md"
    lic.write_text("# License register\n\n## Attribution lines\n\n- Patent data line.\n", encoding="utf-8")
    monkeypatch.setattr(settings, "LAPSE_PUBLIC_DIR", str(tmp_path), raising=False)
    monkeypatch.setattr(settings, "LAPSE_LICENSES_PATH", str(lic), raising=False)
    public._footer_cache.update({"at": 0.0, "lines": None, "mtime": None})
    return tmp_path


def test_the_value_names_the_four_places_and_never_the_answer_itself():
    assert link_headers.link_value("/api/v1/patent/") == ALL
    assert "service-desc" not in link_headers.link_value("/openapi.json")
    assert "describedby" not in link_headers.link_value("/llms.txt") and "</openapi.json>" in link_headers.link_value("/llms.txt")
    assert link_headers.link_value("/changes.txt") == ALL
    mw = list(settings.MIDDLEWARE)   # outside every middleware that changes an answer (only the request log wraps it)
    assert mw.index("lapse_accounts.link_headers.LinkHeadersMiddleware") < mw.index("API.lapse_errors.ProblemDetailsMiddleware")
    assert mw.index("lapse_accounts.link_headers.LinkHeadersMiddleware") == mw.index("lapse_accounts.requestlog.RequestLogMiddleware") + 1


def test_the_root_files_carry_it(client, public_dir):
    for path, ctype in (("/llms.txt", "text/plain"), ("/llms-full.txt", "text/plain"), ("/openapi.json", "application/json"),
                        ("/changes.txt", "text/plain"), ("/LICENSES.md", "text/markdown")):
        r = client.get(path)
        assert r.status_code == 200 and r["Content-Type"].startswith(ctype), path
        assert r["Link"] == link_headers.link_value(path), path
        assert client.head(path)["Link"] == r["Link"], path   # HEAD answers the same headers
    assert client.get("/openapi.json")["Link"].startswith('</docs/>; rel="service-doc"')
    assert client.get("/llms.txt")["Link"] == ('</openapi.json>; rel="service-desc"; type="application/vnd.oai.openapi+json", '
                                               '</docs/>; rel="service-doc"; type="text/html", '
                                               '</api/v1/meta/status/>; rel="status"; type="text/html"')


def test_json_answers_errors_included_carry_it_and_pages_do_not(client, public_dir):
    r = client.get("/api/v1/patent/", {"q": json.dumps({"patent_id": "1"})})   # no key: the upstream 403, JSON
    assert r.status_code == 403 and r["Content-Type"].startswith("application/json") and r["Link"] == ALL
    r = client.get("/api/v1/patent/", {"q": json.dumps({"patent_id": "1"})}, HTTP_ACCEPT="application/problem+json")
    assert r["Content-Type"].startswith("application/problem+json") and r["Link"] == ALL
    r = client.get("/docs/errors/")   # the error index as plain text
    assert r["Content-Type"].startswith("text/plain") and r["Link"] == ALL
    r = client.get("/docs/errors/", HTTP_ACCEPT="text/html")   # the same as a page: its head carries the relations
    assert r["Content-Type"].startswith("text/html") and not r.has_header("Link")


def test_an_answer_with_its_own_link_keeps_it():
    from django.http import HttpResponse, JsonResponse
    from django.test import RequestFactory

    rf = RequestFactory()
    own = '</docs/legal/terms.md>; rel="alternate"; type="text/markdown"'

    def view(request):
        resp = JsonResponse({"a": 1})
        resp["Link"] = own
        return resp

    mw = link_headers.LinkHeadersMiddleware(view)
    assert mw(rf.get("/filing/cn.json"))["Link"] == own
    page = link_headers.LinkHeadersMiddleware(lambda r: HttpResponse("<!doctype html>", content_type="text/html; charset=utf-8"))
    assert not page(rf.get("/agents/")).has_header("Link")
    blob = link_headers.LinkHeadersMiddleware(lambda r: HttpResponse(b"\x89PNG", content_type="image/png"))
    assert not blob(rf.get("/og/site.png")).has_header("Link")
