"""Release AP (PatentRef 1.34.0): a q the API could not read answers 400 ERR_Q with a reason that shows the shape to send.

From the hosted MCP 500s of 2026-12-23 to 12-28 (154, all GET /api/v1/patent/ from search_patents) and the direct ones on
/api/v1/patent/ and /api/v1/assignee/: the operator inside the field ({"field": {"_op": value}}: _text_any, _text_all, _gte,
_contains, _text_phrase, _begins), the operator given a plain value ({"_op": "text"}), and _begins or _contains on a date
field. Each answered 500 (parsing_exception and query_shard_exception left at 500 ERR_ES by API/exceptions.py, an
AttributeError in API/queryparser.py); each answers 400 ERR_Q now, body {"error":true}, with the reason in X-Status-Reason.
A well-formed q gives the same Elasticsearch query (the upstream parser's, recorded in the contract examples) and the same
rows as before. Any answer of 500 or more writes one line to the API log: method, path, exception class and a short
message, never the query string, a key, an email or an address.

  python -m pytest lapse_accounts/tests/test_ap_q_shapes.py -q -p no:cacheprovider
"""
import json
import logging
from pathlib import Path

import pytest
from django.test import Client
from django.urls import resolve

from API import exceptions as X
from API.queryparser import QueryParser

LIST = "/api/v1/patent/"
EXAMPLES = Path(__file__).resolve().parents[2] / "lapse_tools" / "compat" / "contract_examples.json"
ALL3 = ["10000000", "10000001", "10000002"]


@pytest.fixture(autouse=True)
def _room(monkeypatch):
    """Many requests on one Free key: the tests' allowance (5 a month, 45 a minute in conftest.py) raised, as
    test_ap_lapse_search.py raises it."""
    from django.conf import settings

    monkeypatch.setattr(settings, "LAPSE_FREE_MONTHLY_LIMIT", 100000, raising=False)
    monkeypatch.setattr(settings, "LAPSE_FREE_MINUTE_LIMIT", 100000, raising=False)
    monkeypatch.setattr(settings, "LAPSE_IP_PER_MINUTE", 100000, raising=False)


_KEY = {}


@pytest.fixture
def key(client, token_factory):
    """One Free key for the module, minted once from an address of its own (as test_ap_lapse_search.py does): the sign-up
    route's per-address rate is shared with every other suite of the run from 127.0.0.1."""
    import uuid

    from django.conf import settings

    if "k" not in _KEY:
        sub = str(uuid.uuid4())
        token = token_factory(sub=sub, email=f"user-{sub[:8]}@d{sub[:8]}.example.test")
        addr = f"10.{uuid.uuid4().int % 200 + 20}.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250 + 1}"
        r = client.post("/api/v1/meta/keys/", data=json.dumps({"terms_version": settings.LAPSE_TERMS_VERSION}),
                        content_type="application/json", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR=addr)
        assert r.status_code == 201, r.content
        _KEY["k"] = r.json()["api_key"]
    return _KEY["k"]


def get(client, key, q, **params):
    data = {"q": json.dumps(q)}
    data.update({k: json.dumps(v) for k, v in params.items()})
    return client.get(LIST, data, HTTP_X_API_KEY=key)


def refused(r, reason):
    assert r.status_code == 400, (r.status_code, r.get("X-Status-Reason"))
    assert r.content == b'{"error":true}'
    assert r["X-Status-Reason-Code"] == "ERR_Q"
    assert r["X-Status-Reason"] == reason, r["X-Status-Reason"]


OUT = 'q could not be read: put the operator outside the field, like '

# ---- the operator inside the field: each operator seen in the logs, as the 149 calls sent it
INSIDE_OUT = [
    ({"assignees.assignee_organization": {"_text_any": "Google Microsoft Amazon"}},
     OUT + '{"_text_any":{"assignees.assignee_organization":"Google Microsoft Amazon"}}, '
           'not {"assignees.assignee_organization":{"_text_any":"Google Microsoft Amazon"}}'),
    ({"assignees.assignee_organization": {"_text_all": "pool cleaner"}},
     OUT + '{"_text_all":{"assignees.assignee_organization":"pool cleaner"}}, not {"assignees.assignee_organization":{"_text_all":"pool cleaner"}}'),
    ({"patent_date": {"_gte": "2018-01-01"}},
     OUT + '{"_gte":{"patent_date":"2018-01-01"}}, not {"patent_date":{"_gte":"2018-01-01"}}'),
    ({"applicants.applicant_organization": {"_contains": "Acme"}},
     OUT + '{"_contains":{"applicants.applicant_organization":"Acme"}}, not {"applicants.applicant_organization":{"_contains":"Acme"}}'),
    ({"patent_title": {"_text_phrase": "polymer film"}},
     OUT + '{"_text_phrase":{"patent_title":"polymer film"}}, not {"patent_title":{"_text_phrase":"polymer film"}}'),
    ({"patent_title": {"_begins": "Inject"}},
     OUT + '{"_begins":{"patent_title":"Inject"}}, not {"patent_title":{"_begins":"Inject"}}'),
    ({"patent_date": {"_gte": "2018-01-01", "_lte": "2018-12-31"}},
     OUT + '{"_and":[{"_gte":{"patent_date":"2018-01-01"}},{"_lte":{"patent_date":"2018-12-31"}}]}, '
           'not {"patent_date":{"_gte":"2018-01-01","_lte":"2018-12-31"}}'),
    ({"_and": [{"patent_date": {"_gte": "2018-01-01"}}, {"patent_title": {"_text_any": "film"}}]},
     OUT + '{"_gte":{"patent_date":"2018-01-01"}}, not {"patent_date":{"_gte":"2018-01-01"}}'),
    ({"_or": [{"patent_type": "utility"}, {"patent_title": {"_text_all": "polymer film"}}]},
     OUT + '{"_text_all":{"patent_title":"polymer film"}}, not {"patent_title":{"_text_all":"polymer film"}}'),
    ({"patent_title": {"_or": [{"patent_title": "film"}]}},
     'q could not be read: _or is inside the field patent_title. Put _or outside the fields, like '
     '{"_or":[{"patent_title":"pool"},{"patent_date":"2020-01-07"}]}'),
]


@pytest.mark.parametrize("q, reason", INSIDE_OUT, ids=[json.dumps(q)[:60] for q, _ in INSIDE_OUT])
def test_the_operator_inside_the_field_is_400_with_the_shape_to_send(client, key, q, reason):
    refused(get(client, key, q), reason)


def test_a_post_body_gets_the_same_answer(client, key):
    q, reason = INSIDE_OUT[0]
    r = client.post(LIST, data=json.dumps({"q": q}), content_type="application/json", HTTP_X_API_KEY=key)
    refused(r, reason)


def test_an_object_of_other_keys_in_a_field_is_400_from_the_backend(client, key):
    """{"field": {"award_number": ...}} reaches the search backend (an object that is not the grammar's goes on, as an
    Elasticsearch match object would), whose parsing_exception now answers 400."""
    refused(get(client, key, {"patent_title": {"award_number": "x"}}),
            "q could not be read: a field's value is an object holding award_number. Name a nested field with a dot, like "
            '{"assignees.assignee_organization":"Acme"}. Put the operator outside the field, like {"_text_any":{"patent_title":"pool"}}')


# ---- the operator given a plain value (the 5 AttributeErrors), and the other values of the wrong JSON type
PLAIN = [
    ({"_text_any": "pool cleaner"},
     'q could not be read: _text_any takes an object of one field and its value, like {"_text_any":{"patent_title":"pool cleaner"}}, not "pool cleaner"'),
    ({"_text_all": "pool"},
     'q could not be read: _text_all takes an object of one field and its value, like {"_text_all":{"patent_title":"pool"}}, not "pool"'),
    ({"_gte": "2018-01-01"},
     'q could not be read: _gte takes an object of one field and its value, like {"_gte":{"patent_date":"2018-01-01"}}, not "2018-01-01"'),
    ({"_contains": ["a", "b"]},
     'q could not be read: _contains takes an object of one field and its value, like {"_contains":{"patent_title":"pool"}}, not ["a","b"]'),
    ({"_begins": {}},
     'q could not be read: _begins takes an object of one field and its value, like {"_begins":{"patent_title":"pool"}}, not {}'),
    ({"_text_phrase": None},
     'q could not be read: _text_phrase takes an object of one field and its value, like {"_text_phrase":{"patent_title":"pool"}}, not null'),
    ({"_and": {"patent_title": "film"}},
     'q could not be read: _and takes a list of criteria, like {"_and":[{"patent_date":"2020-01-07"},{"patent_type":"utility"}]}, '
     'not {"patent_title":"film"}'),
    ({"_or": "film"},
     'q could not be read: _or takes a list of criteria, like {"_or":[{"patent_date":"2020-01-07"},{"patent_type":"utility"}]}, not "film"'),
    ({"_and": ["film"]},
     'q could not be read: "film" where a criterion was expected. Each criterion is an object of one key, like '
     '{"patent_title":"pool"} or {"_text_any":{"patent_title":"pool"}}'),
    ({"_and": [{}]},
     'q could not be read: an empty object {} where a criterion was expected, like {"patent_title":"pool"}'),
    ({"_not": 5},
     'q could not be read: 5 where a criterion was expected. Each criterion is an object of one key, like '
     '{"patent_title":"pool"} or {"_text_any":{"patent_title":"pool"}}'),
    ({"_neq": "design"},
     'q could not be read: "design" where a criterion was expected. Each criterion is an object of one key, like '
     '{"patent_title":"pool"} or {"_text_any":{"patent_title":"pool"}}'),
]


@pytest.mark.parametrize("q, reason", PLAIN, ids=[json.dumps(q)[:60] for q, _ in PLAIN])
def test_a_value_of_the_wrong_json_type_is_400_not_a_crash(client, key, q, reason):
    refused(get(client, key, q), reason)


def test_a_list_where_a_criterion_goes_keeps_the_upstream_text(client, key):
    refused(get(client, key, {"_and": [[{"patent_id": "1"}]]}), X.LIST_WHERE_OBJECT)


def test_a_non_ascii_value_is_shown_as_ascii(client, key):
    r = get(client, key, {"patent_title": {"_text_any": "b\u00e4der"}})
    refused(r, OUT + '{"_text_any":{"patent_title":"b\\u00e4der"}}, not {"patent_title":{"_text_any":"b\\u00e4der"}}')


# ---- _begins and _contains on a date, number or boolean field (query_shard_exception, 500 before)
DATE = ('q could not be read: patent_date is a date field. Date fields take _gte, _lte, _gt, _lt or an exact date, '
        'like {"_gte":{"patent_date":"2020-01-01"}}, not _begins or _contains')
SHARD = [
    ({"_contains": {"patent_date": "2018"}}, DATE),
    ({"_begins": {"patent_date": "2018-06"}}, DATE),
    ({"_and": [{"patent_type": "utility"}, {"_contains": {"patent_date": "06-19"}}]}, DATE),
    ({"_begins": {"withdrawn": "f"}},
     "q could not be read: withdrawn is a boolean field. It takes an exact value, _gte, _lte, _gt or _lt, not _begins or _contains"),
]


@pytest.mark.parametrize("q, reason", SHARD, ids=[json.dumps(q)[:60] for q, _ in SHARD])
def test_a_wildcard_on_a_date_or_boolean_field_is_400(client, key, q, reason):
    refused(get(client, key, q), reason)


# ---- a well-formed q: the same answers as before
WELL = [
    ({"_gte": {"patent_date": "2018-01-01"}}, ALL3),
    ({"_text_any": {"patent_title": "film molding"}}, ["10000001", "10000002"]),
    ({"_text_all": {"patent_title": "polymer film"}}, ["10000002"]),
    ({"_text_phrase": {"patent_title": "polymer film"}}, ["10000002"]),
    ({"_begins": {"patent_title": "Inject"}}, ["10000001"]),
    ({"_contains": {"patent_title": "ADAR"}}, ["10000000"]),
    ({"_and": [{"patent_date": "2018-06-19"}, {"_not": {"patent_id": "10000001"}}]}, ["10000000", "10000002"]),
    ({"_or": [{"patent_id": "10000000"}, {"_neq": {"patent_type": "utility"}}]}, ["10000000"]),
    ({"patent_id": ["10000000", "10000002"]}, ["10000000", "10000002"]),
    ({"patent_title": {"query": "polymer film", "operator": "and"}}, ["10000002"]),
]


@pytest.mark.parametrize("q, ids", WELL, ids=[json.dumps(q)[:60] for q, _ in WELL])
def test_a_well_formed_q_answers_as_before(client, key, q, ids):
    r = get(client, key, q, f=["patent_id"], s=[{"patent_id": "asc"}])
    assert r.status_code == 200, (r.status_code, r.get("X-Status-Reason"))
    body = r.json()
    assert [p["patent_id"] for p in body["patents"]] == ids and body["total_hits"] == len(ids)
    assert r.get("X-Status-Reason") is None and r.get("X-Status-Reason-Code") is None


def _view_config(endpoint):
    view = resolve(endpoint).func.view_class()
    return view.__class__.__name__, view.nested_paths, view.field_list, view.keyword_field_translations


def test_every_contract_example_parses_to_the_upstream_parsers_query():
    """The 30 contract examples (lapse_tools/compat/contract_examples.json) carry the Elasticsearch query upstream's own
    parser made from their q; the parser of release AP makes the same one, the documented doc bug aside."""
    doc = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    checked = 0
    for ex in doc["examples"]:
        want = ex.get("es_query_from_real_parser")
        if want is None or ex.get("q") is None or "DOC_BUG" in ex["id"]:
            continue
        name, nested, fields, kw = _view_config(ex["endpoint"])
        q, o = ex["q"], ex.get("o") or {}
        if name == "PatentList" and o.get("exclude_withdrawn", True) and '{"withdrawn": true}' not in json.dumps(q):
            q = {"_and": [{"withdrawn": False}, q]}
        got = QueryParser().generate_search_query(q, nested, fields, kw, o.get("pad_patent_id", False))
        assert got == want, ex["id"]
        checked += 1
    assert checked >= 25, checked


def test_the_doc_bug_example_is_400_with_its_own_shape():
    doc = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    bug = next(ex for ex in doc["examples"] if "DOC_BUG" in ex["id"])
    from API.exceptions import InvalidQueryStringError

    name, nested, fields, kw = _view_config(bug["endpoint"])
    with pytest.raises(InvalidQueryStringError) as e:
        QueryParser().generate_search_query(bug["q"], nested, fields, kw)
    assert str(e.value).startswith(OUT + '{"_text_any":{"assignees.assignee_organization":"Google Microsoft Amazon"}}')


def test_the_contract_runner_expects_400_for_the_doc_bug():
    import importlib.util

    path = EXAMPLES.parent / "run_contract.py"
    spec = importlib.util.spec_from_file_location("run_contract_ap", path)
    rc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rc)
    assert rc.expected_status({"id": "ex4_DOC_BUG_field_outside_operator"}) == (400, "ERR_Q")
    assert rc.expected_status({"id": "ref_eq_single"}) == (200, None)


# ---- the handler's reasons, alone
def test_the_backend_reasons():
    assert X.parsing_reason("[match] query does not support [_text_any]").startswith(
        "q could not be read: the operator _text_any is inside a field. Put the operator outside the field")
    assert X.parsing_reason("[order] unknown value [up]") == (
        's could not be read ([order] unknown value [up]). A sort is a list of objects of one field each, like [{"patent_date":"desc"}]')
    assert X.parsing_reason("unknown query [foo]") == (
        'q could not be read (unknown query [foo]). Put the operator outside the field, like {"_text_any":{"patent_title":"pool"}}')
    assert X.shard_reason("Can only use prefix queries on keyword, text and wildcard fields - not on [patent_year] which is "
                          "of type [long]") == ("q could not be read: patent_year is a long field. It takes an exact value, "
                                                "_gte, _lte, _gt or _lt, not _begins or _contains")
    assert X.shard_reason("No mapping found for [patent_title.keyword] in order to sort on") == (
        "s could not be read: the data in service cannot sort on patent_title.keyword")
    assert X.header_text("a\r\nb\u00e4" + "x" * 500).startswith("a b?x") and len(X.header_text("x" * 900)) == X.REASON_MAX


def test_elasticsearchs_own_query_shard_exception_reads_failed_shards():
    """Elasticsearch puts the cause of a query_shard_exception in failed_shards (a number_format_exception stays 400 with
    upstream's text); without failed_shards, as the SQLite backend sends it, the reason comes from root_cause."""
    from django.test import RequestFactory

    from API.search_sqlite import es_error

    req = RequestFactory().get(LIST)
    err = es_error("query_shard_exception", "failed to create query")
    err.body["error"]["failed_shards"] = [{"reason": {"type": "query_shard_exception", "caused_by": {
        "type": "number_format_exception", "reason": 'For input string: "abc"'}}}]
    r = X.custom_exception_handler(err, {"request": req})
    assert r.status_code == 400 and r["X-Status-Reason"] == 'Invalid number supplied For input string: "abc"'
    err2 = es_error("query_shard_exception", "Can only use wildcard queries on keyword and text fields - not on [patent_date] "
                    "which is of type [date]")
    r2 = X.custom_exception_handler(err2, {"request": req})
    assert r2.status_code == 400 and r2["X-Status-Reason"] == DATE and r2["X-Status-Reason-Code"] == "ERR_Q"


# ---- one log line for each 500
@pytest.fixture
def api_log(caplog):
    logger = logging.getLogger("API")
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="API")
    yield caplog
    logger.removeHandler(caplog.handler)


def test_an_unexpected_500_logs_one_line_without_the_query_or_personal_data(key, api_log, monkeypatch):
    from API import PVAPIViews

    def boom(self, *a, **k):
        raise RuntimeError("boom for someone@example.com from 203.0.113.9 with key abcdefghijklmnopqrstuvwxyz0123456789\nline 2")

    monkeypatch.setattr(PVAPIViews.PVAPIView, "query_handler", boom)
    c = Client(raise_request_exception=False)
    r = c.get(LIST, {"q": json.dumps({"patent_title": "secret-query-text"})}, HTTP_X_API_KEY=key)
    assert r.status_code == 500
    lines = [rec.getMessage() for rec in api_log.records if rec.getMessage().startswith("API ")]
    assert lines == ["API 500: GET /api/v1/patent/ RuntimeError: boom for [email] from [address] with key [token] line 2"], lines
    text = " ".join(rec.getMessage() for rec in api_log.records)
    assert "secret-query-text" not in text and "example.com" not in text and "203.0.113.9" not in text and key not in text


def test_an_es_shaped_500_logs_its_line_too(key, api_log, monkeypatch):
    from API import PVAPIViews
    from API.search_sqlite import es_error

    def broken(self, *a, **k):
        raise es_error("search_phase_execution_exception", "all shards failed", status=500)

    monkeypatch.setattr(PVAPIViews.PVAPIView, "query_handler", broken)
    r = Client(raise_request_exception=False).post(LIST, data=json.dumps({"q": {"patent_id": "10000000"}}),
                                                     content_type="application/json", HTTP_X_API_KEY=key)
    assert r.status_code == 500 and r["X-Status-Reason-Code"] == "ERR_ES" and r["X-Status-Reason"] == "Internal Server Error"
    lines = [rec.getMessage() for rec in api_log.records if rec.getMessage().startswith("API ")]
    assert len(lines) == 1 and lines[0].startswith("API 500: POST /api/v1/patent/ ApiError: "), lines


def test_a_400_writes_no_500_line(client, key, api_log):
    refused(get(client, key, INSIDE_OUT[2][0]), INSIDE_OUT[2][1])
    assert not [rec for rec in api_log.records if rec.getMessage().startswith("API ")]
