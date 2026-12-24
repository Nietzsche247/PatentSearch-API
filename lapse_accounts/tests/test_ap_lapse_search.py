"""Release AP (PatentRef 1.34.0): q and s on the stored lapse group, and the group answered from the stored row.

The fixture of test_lapse_group.py (a ten-patent search database and its Lapse catalog), plus the three tables release AP's
weekly build writes into the catalog (patentref lapse/lapse_index.py: lapse_index, fee_windows, lapse_index_stats), written
here by the same code (lapse_index.compute over this fork's API/lapse_group.py) from a small fee record. Every query of the
operator matrix runs three ways: the lapse criterion as an EXISTS probe (the stats call every value of a ten-row table
dense), as an IN set (DENSE_NESTED raised past 1), and joined (a sort on a lapse field), and must find exactly the patents
whose stored row passes the same test in Python. The status engine is lapse.expiry from a patentref checkout
(LAPSE_REPO_DIR), as for test_lapse_group.py.

  python -m pytest lapse_accounts/tests/test_ap_lapse_search.py -q -p no:cacheprovider
"""
import json
import os
import sqlite3
import sys

import pytest

from API import lapse_group as LG
from API.search_sqlite import LapseSQLiteSearch, Translator
from lapse_accounts.tests.test_lapse_group import REPO_DIR, lapse_env  # noqa: F401  (lapse_env is a fixture)

AS_OF = "2026-10-06"
# the fee record of four fixture patents, packed as patentref lapse/lapse_index.py load_events packs it: (events, the entity
# flag of the last line, the grant date the record gives)
EVENTS = {
    "8087108": ("20151102:REM.;20160103:EXP.", "N", "20120103"),
    "10000364": ("20210701:M1551;20251010:M2552", "Y", "20180619"),
    "6671888": ("20070601:M1551;20110630:M1552;20160129:EXP.;20170830:PMFG;20170830:M1553;20170830:M1557", "N", "20040106"),
    "4890344": ("19930701:M170", "N", "19900102"),
}
ALL = ["10000364", "6671888", "8087108", "4890344", "11086507", "7208489", "6459001", "9527819", "9087778", "6419129"]


def _close_thread_connections():
    import gc

    for name in ("con", "memo_con"):
        c = getattr(LapseSQLiteSearch._local, name, None)
        if c is not None:
            try:
                c.close()
            except sqlite3.Error:
                pass
    LapseSQLiteSearch._local.__dict__.clear()
    LapseSQLiteSearch._meta_cache.clear()
    gc.collect()


@pytest.fixture(autouse=True)
def _room_for_the_matrix(monkeypatch):
    """The matrix sends hundreds of requests on one Free key; the tests' allowance is 5 a month and 45 a minute
    (conftest.py), and one address may have 300 keyed requests admitted a minute, so all three are raised here as
    test_structure_s1d.py raises them."""
    from django.conf import settings

    monkeypatch.setattr(settings, "LAPSE_FREE_MONTHLY_LIMIT", 100000, raising=False)
    monkeypatch.setattr(settings, "LAPSE_FREE_MINUTE_LIMIT", 100000, raising=False)
    monkeypatch.setattr(settings, "LAPSE_IP_PER_MINUTE", 100000, raising=False)


_KEY = {}


@pytest.fixture
def user_key(client, token_factory):
    """One Free key for the module, minted once from an address of its own (as test_structure_s1d.py mint_key): the
    sign-up route's per-address rate is shared with every other suite of the run from 127.0.0.1. Same shape as the
    conftest fixture it stands in for: (token, key value, prefix)."""
    import uuid

    from django.conf import settings

    if "k" not in _KEY:
        sub = str(uuid.uuid4())
        token = token_factory(sub=sub, email=f"user-{sub[:8]}@d{sub[:8]}.example.test")
        addr = f"10.{uuid.uuid4().int % 200 + 20}.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250 + 1}"
        r = client.post("/api/v1/meta/keys/", data=json.dumps({"terms_version": settings.LAPSE_TERMS_VERSION}),
                        content_type="application/json", HTTP_AUTHORIZATION="Bearer " + token, REMOTE_ADDR=addr)
        assert r.status_code == 201, r.content
        body = r.json()
        _KEY["k"] = (token, body["api_key"], body["prefix"])
    return _KEY["k"]


@pytest.fixture(autouse=True)
def _closed_connections():
    """The fixture of test_lapse_group.py writes its files again for every test. Windows refuses to delete a file a
    connection still holds, so the connection the last test's requests left on this thread is closed first (on Linux
    the old file was simply unlinked)."""
    _close_thread_connections()
    yield
    _close_thread_connections()


def _li():
    if REPO_DIR and REPO_DIR not in sys.path:
        sys.path.insert(0, REPO_DIR)
    from lapse import lapse_index
    return lapse_index


def write_stored(env, events=EVENTS):
    """The stored group in the fixture catalog, as the weekly build writes it (in process, one batch)."""
    LI = _li()
    # URI filenames on, as the API opens its connection (API/lapse_group.attach ATTACHes the catalog by a file: URI)
    con = sqlite3.connect("file:" + env["search"].replace("\\", "/"), uri=True)
    try:
        # the API file's own row count, as build_sample.py writes it, so the IN or EXISTS choice has its denominator
        con.execute("CREATE TABLE IF NOT EXISTS _lapse_value_stats(tbl TEXT, col TEXT, val TEXT, n INTEGER)")
        con.execute("DELETE FROM _lapse_value_stats WHERE tbl = 'patents' AND col = '*'")
        con.execute("INSERT INTO _lapse_value_stats SELECT 'patents', '*', NULL, count(*) FROM patents")
        con.commit()
        cat = LG.attach(con, os.path.realpath(env["catalog"]))
        assert cat is not None, "the fixture catalog could not be attached"
        cat["as_of"] = AS_OF
        ids = [str(r[0]) for r in con.execute("SELECT patent_id FROM patents ORDER BY rowid")]
        got = LI.compute(con, cat, LG, ids, events)
    finally:
        con.close()
    w = sqlite3.connect(env["catalog"])
    try:
        LI._create(w)
        w.executemany(f"INSERT INTO lapse_index VALUES ({','.join('?' * len(LI.COLUMNS))})", [v[0] for v in got.values()])
        w.executemany(f"INSERT INTO fee_windows VALUES ({','.join('?' * len(LI.WINDOW_COLUMNS))})", [r for v in got.values() for r in v[1]])
        LI._indexes(w)
        LI.write_stats(w)
        w.commit()
    finally:
        w.close()
    LapseSQLiteSearch._local.__dict__.clear()
    LapseSQLiteSearch._meta_cache.clear()
    return got


def stored_rows(env):
    con = sqlite3.connect(env["catalog"])
    con.row_factory = sqlite3.Row
    try:
        return {r["patent_id"]: dict(r) for r in con.execute("SELECT * FROM lapse_index")}
    finally:
        con.close()


def _get(client, key, q, f=None, s=None, o=None):
    params = {"q": json.dumps(q)}
    if f is not None:
        params["f"] = json.dumps(f)
    if s is not None:
        params["s"] = json.dumps(s)
    if o is not None:
        params["o"] = json.dumps(o)
    return client.get("/api/v1/patent/", params, HTTP_X_API_KEY=key)


def _ids(r):
    assert r.status_code == 200, (r.status_code, r.get("X-Status-Reason"), r.content[:300])
    body = r.json()
    return [p["patent_id"] for p in body["patents"]], body["total_hits"]


# ------------------------------------------------------------------ the stored shape

def test_the_stored_columns_are_patentrefs_columns():
    assert tuple(LG.STORED_COLUMNS) == tuple(_li().COLUMNS)
    assert set(LG.QUERY_TYPES) <= set(LG.STORED_COLUMNS) and "patent_id" not in LG.QUERY_TYPES
    assert set(LG.LAPSE_FIELDS) - set(LG.QUERY_TYPES) == {"expiry_basis", "reinstatement_possible", "fwd_early", "fwd_late",
                                                           "data_version", "fee_windows"}


def test_the_group_from_the_stored_row_equals_the_computed_group(client, user_key, lapse_env):
    _, key, _ = user_key
    r = _get(client, key, {"patent_id": ALL}, ["patent_id", "lapse"], o={"size": 100})
    assert r.status_code == 200, r.content
    live = {p["patent_id"]: p["lapse"][0] for p in r.json()["patents"]}
    assert len(live) == len(ALL) and all(g["fee_windows"] is None and g["next_fee_due"] is None for g in live.values())
    write_stored(lapse_env)
    r = _get(client, key, {"patent_id": ALL}, ["patent_id", "lapse"], o={"size": 100})
    stored = {p["patent_id"]: p["lapse"][0] for p in r.json()["patents"]}
    assert set(stored) == set(live)
    for pid, g in stored.items():
        assert list(g) == list(live[pid]), pid
        for k, v in g.items():
            if k not in ("fee_windows", "next_fee_due"):
                assert v == live[pid][k], (pid, k, v, live[pid][k])
        assert isinstance(g["fee_windows"], list)
    # US 8087108: granted 2012-01-03, the fee record's expiry entry 2016-01-03; the 3.5-year fee was the one not paid
    f = stored["8087108"]
    assert f["expired_on"] == "2016-01-03" and f["missed_fee"] == 3.5 and f["lapse_date"] == "2016-01-03"
    # one window: the 3.5-year one (due_by 2015-07-03 was the observed Independence Day, 2016-01-03 a Sunday)
    assert f["fee_windows"] == [{"window": 3.5, "due_from": "2015-01-03", "due_by": "2015-07-06", "grace_end": "2016-01-04",
                                 "paid_on": None, "entity": "undiscounted"}]
    assert f["next_fee_due"] is None
    # US 10000364 (active): 3.5 and 7.5 paid, so the next fee due is the 11.5-year one
    a = stored["10000364"]
    assert [w["window"] for w in a["fee_windows"]] == [3.5, 7.5, 11.5]
    assert a["fee_windows"][1]["paid_on"] == "2025-10-10" and a["fee_windows"][1]["entity"] == "small"
    assert a["next_fee_due"] == "2029-12-19" and a["expired_on"] is None and a["missed_fee"] is None
    # US 6671888: the 11.5-year fee paid on 2017-08-30 with the petition that revived it
    t = stored["6671888"]
    assert t["fee_windows"][2]["paid_on"] == "2017-08-30" and t["expiry_status"] == "expired_term" and t["next_fee_due"] is None


def test_subfields_of_the_stored_group(client, user_key, lapse_env):
    _, key, _ = user_key
    write_stored(lapse_env)
    r = _get(client, key, {"patent_id": "8087108"}, ["patent_id", "lapse.expired_on", "lapse.missed_fee", "lapse.fee_windows"])
    assert r.status_code == 200, r.content
    assert r.json()["patents"][0]["lapse"] == [{"expired_on": "2016-01-03", "missed_fee": 3.5, "fee_windows": [
        {"window": 3.5, "due_from": "2015-01-03", "due_by": "2015-07-06", "grace_end": "2016-01-04", "paid_on": None,
         "entity": "undiscounted"}]}]


# ------------------------------------------------------------------ the operator matrix

def _want(rows, field, op, v):
    t = LG.QUERY_TYPES[field]

    def norm(x):
        if x is None:
            return None
        return bool(x) if t == "boolean" else x
    out = []
    for pid, r in rows.items():
        rv = norm(r[field])
        vals = [norm(x) for x in v] if isinstance(v, list) else [norm(v)]
        if op == "_eq":
            ok = rv in vals
        elif op == "_neq":
            ok = rv not in vals
        elif rv is None:
            ok = False
        else:
            ok = {"_gt": rv > vals[0], "_gte": rv >= vals[0], "_lt": rv < vals[0], "_lte": rv <= vals[0]}[op]
        if ok:
            out.append(pid)
    return sorted(out)


def _cases(rows):
    out = []
    for field, t in LG.QUERY_TYPES.items():
        vals = sorted({r[field] for r in rows.values() if r[field] is not None}, key=str)
        if not vals:
            continue
        mid = vals[len(vals) // 2]
        v = bool(mid) if t == "boolean" else mid
        out.append((field, "_eq", v))
        out.append((field, "_neq", v))
        if t in ("date", "float"):
            out += [(field, op, v) for op in ("_gt", "_gte", "_lt", "_lte")]
        if len(vals) >= 2:
            lst = [bool(vals[0]), bool(vals[-1])] if t == "boolean" else [vals[0], vals[-1]]
            out.append((field, "_eq", lst))
    return out


@pytest.fixture(params=["auto", "exists", "in", "join", "walk"])
def shape(request, monkeypatch):
    """auto: as served (on ten rows every lapse criterion is broad, so a default-order page walks the stored group);
    exists and in: the probe and the set form on a walk of the patents; join: a sort on a lapse field; walk: the probe
    form's walk of the stored group in patent_id order, forced."""
    if request.param in ("exists", "in"):
        monkeypatch.setattr(Translator, "LAPSE_FORM", request.param)
        monkeypatch.setattr(LapseSQLiteSearch, "LAPSE_WALK", False)
    if request.param == "walk":
        monkeypatch.setattr(Translator, "LAPSE_FORM", "exists")
    return request.param


def _run(client, key, q, shape):
    s = [{"lapse.as_of": "asc"}, {"patent_id": "asc"}] if shape == "join" else None
    ids, total = _ids(_get(client, key, q, ["patent_id"], s, {"size": 100}))
    return sorted(ids), total


def test_operator_matrix_on_every_queryable_field(client, user_key, lapse_env, shape):
    _, key, _ = user_key
    write_stored(lapse_env)
    rows = stored_rows(lapse_env)
    cases = _cases(rows)
    assert {c[0] for c in cases} >= {"expiry_status", "expiry_date_estimated", "fee_status", "lapse_date", "expired_on", "missed_fee",
                                     "sleeper_flag", "next_fee_due", "as_of"}
    for field, op, v in cases:
        want = _want(rows, field, op, v)
        q = {f"lapse.{field}": v} if op == "_eq" else {op: {f"lapse.{field}": v}}
        got, total = _run(client, key, q, shape)
        assert got == want and total == len(want), (shape, field, op, v, got, want)
        if op == "_eq" and not isinstance(v, list):
            got2, _ = _run(client, key, {"_eq": {f"lapse.{field}": v}}, shape)
            assert got2 == want, (shape, field, "_eq form", v)


def test_and_or_and_not_with_other_criteria(client, user_key, lapse_env, shape):
    _, key, _ = user_key
    write_stored(lapse_env)
    rows = stored_rows(lapse_env)
    q = {"_and": [{"lapse.expiry_status": "active"}, {"_gte": {"lapse.expiry_date_estimated": "2030-01-01"}}]}
    want = sorted(p for p, r in rows.items() if r["expiry_status"] == "active" and (r["expiry_date_estimated"] or "") >= "2030-01-01")
    assert _run(client, key, q, shape) == (want, len(want))
    q = {"_or": [{"lapse.fee_status": "lapsed"}, {"lapse.sleeper_flag": True}]}
    want = sorted(p for p, r in rows.items() if r["fee_status"] == "lapsed" or r["sleeper_flag"] == 1)
    assert _run(client, key, q, shape) == (want, len(want))
    q = {"_not": {"lapse.expiry_status": "active"}}
    want = sorted(p for p, r in rows.items() if r["expiry_status"] != "active")
    assert _run(client, key, q, shape) == (want, len(want))
    # with a criterion of the patent itself and one of another group
    q = {"_and": [{"lapse.fee_status": "lapsed"}, {"_text_any": {"patent_title": "pool brush"}}]}
    assert _run(client, key, q, shape) == (["8087108"], 1)
    q = {"_and": [{"_gte": {"lapse.next_fee_due": "2029-01-01"}}, {"application.filing_date": "2015-03-20"}]}
    assert _run(client, key, q, shape) == (["10000364"], 1)
    # a partial date spans its unit, as on every date field
    q = {"lapse.expired_on": "2016"}
    assert _run(client, key, q, shape) == (["8087108"], 1)


def test_q_and_f_read_the_same_row(client, user_key, lapse_env):
    _, key, _ = user_key
    write_stored(lapse_env)
    for status in ("active", "expired_term", "expired_fee_nonpayment", "unknown"):
        r = _get(client, key, {"lapse.expiry_status": status}, ["patent_id", "lapse.expiry_status"], o={"size": 100})
        assert r.status_code == 200, r.content
        assert all(p["lapse"][0]["expiry_status"] == status for p in r.json()["patents"])


# ------------------------------------------------------------------ sorting and cursors

def _sorted_want(rows, field, order):
    have = sorted((p for p in rows if rows[p][field] is not None), key=lambda p: p)
    have = sorted(have, key=lambda p: rows[p][field], reverse=(order == "desc"))
    return have + sorted(p for p in rows if rows[p][field] is None)


@pytest.mark.parametrize("field", ["expiry_date_estimated", "lapse_date", "next_fee_due", "expired_on"])
@pytest.mark.parametrize("order", ["asc", "desc"])
def test_sort_on_a_lapse_field_missing_last_and_cursor_pages(client, user_key, lapse_env, field, order):
    _, key, _ = user_key
    write_stored(lapse_env)
    rows = stored_rows(lapse_env)
    want = _sorted_want(rows, field, order)
    s = [{f"lapse.{field}": order}, {"patent_id": "asc"}]
    f = ["patent_id", f"lapse.{field}"]
    ids, total = _ids(_get(client, key, {"patent_id": ALL}, f, s, {"size": 100}))
    assert ids == want and total == len(ALL)
    seen, after = [], None
    for _ in range(10):
        o = {"size": 3} if after is None else {"size": 3, "after": after}
        r = _get(client, key, {"patent_id": ALL}, f, s, o)
        assert r.status_code == 200, r.content
        page = r.json()["patents"]
        if not page:
            break
        seen += [p["patent_id"] for p in page]
        last = page[-1]
        after = [last["lapse"][0][field], last["patent_id"]]
    assert seen == want


def test_sort_on_a_lapse_field_with_a_lapse_filter(client, user_key, lapse_env):
    _, key, _ = user_key
    write_stored(lapse_env)
    rows = stored_rows(lapse_env)
    want = [p for p in _sorted_want(rows, "expiry_date_estimated", "desc") if rows[p]["expiry_status"] != "active"]
    ids, total = _ids(_get(client, key, {"_neq": {"lapse.expiry_status": "active"}}, ["patent_id"],
                           [{"lapse.expiry_date_estimated": "desc"}, {"patent_id": "asc"}], {"size": 100}))
    assert ids == want and total == len(want)


# ------------------------------------------------------------------ counts and page plans

def test_a_count_of_lapse_criteria_alone_reads_the_stored_group_only(client, user_key, lapse_env, monkeypatch):
    _, key, _ = user_key
    write_stored(lapse_env)
    rows = stored_rows(lapse_env)
    seen = []
    real = LapseSQLiteSearch._run

    def spy(self, sql, params, *a, **k):
        seen.append(sql)
        return real(self, sql, params, *a, **k)
    monkeypatch.setattr(LapseSQLiteSearch, "_run", spy)
    q = {"_or": [{"lapse.expiry_status": "active"}, {"_gte": {"lapse.expired_on": "2016-01-01"}}]}
    want = sorted(p for p, r in rows.items() if r["expiry_status"] == "active" or (r["expired_on"] or "") >= "2016-01-01")
    ids, total = _ids(_get(client, key, q, ["patent_id"], o={"size": 100}))
    assert sorted(ids) == want and total == len(want)
    counts = [s for s in seen if "count(*)" in s]
    assert counts and counts[-1].startswith('SELECT (SELECT count(*) FROM cat."lapse_index" li WHERE')
    assert "- (SELECT count(*) FROM cat.\"lapse_index\" li WHERE li.\"expiry_status\" = 'withdrawn' AND" in counts[-1]
    # with a criterion on another group: a set keyed by patent_id beside the stored row, still without the patents table
    seen.clear()
    ids, total = _ids(_get(client, key, {"_and": [{"_neq": {"lapse.expiry_status": "withdrawn"}}, {"application.filing_date": "2015-03-20"}]},
                           ["patent_id"]))
    assert ids == ["10000364"] and total == 1
    c = [s for s in seen if "count(*)" in s][-1]
    assert c.startswith('SELECT (SELECT count(*) FROM cat."lapse_index" li WHERE') and 'li."patent_id" IN (SELECT c."_pid" FROM "patents__application"' in c
    # with a criterion of the patent itself the count takes the usual path
    seen.clear()
    _ids(_get(client, key, {"_and": [{"lapse.expiry_status": "active"}, {"_gte": {"patent_date": "2000-01-01"}}]}, ["patent_id"]))
    assert [s for s in seen if "count(*)" in s][-1].startswith('SELECT count(*) FROM "patents" m')
    # a stored group that lacks a patent of the file: the usual path, and the same totals
    con = sqlite3.connect(lapse_env["catalog"])
    con.execute("DELETE FROM lapse_index WHERE patent_id = '4890344'")
    con.execute("UPDATE lapse_index_stats SET n = n - 1 WHERE col = '*'")
    con.commit()
    con.close()
    _close_thread_connections()
    seen.clear()
    ids, total = _ids(_get(client, key, q, ["patent_id"], o={"size": 100}))
    want = [p for p in want if p != "4890344"]
    assert sorted(ids) == want and total == len(want)
    assert [s for s in seen if "count(*)" in s][-1].startswith('SELECT count(*) FROM "patents" m')


def test_a_page_sorted_on_a_lapse_field_takes_other_groups_as_sets(client, user_key, lapse_env, monkeypatch):
    _, key, _ = user_key
    write_stored(lapse_env)
    seen = []
    real = LapseSQLiteSearch._run

    def spy(self, sql, params, *a, **k):
        seen.append(sql)
        return real(self, sql, params, *a, **k)
    monkeypatch.setattr(LapseSQLiteSearch, "_run", spy)
    monkeypatch.setattr(Translator, "DENSE_NESTED", 0.0)   # every group dense: the probe form wherever it is allowed
    r = _get(client, key, {"_and": [{"lapse.sleeper_flag": False}, {"application.filing_date": "2015-03-20"}]}, ["patent_id"],
             [{"lapse.prior": "desc"}, {"patent_id": "asc"}], {"size": 10})
    assert r.status_code == 200, r.content
    page = [s for s in seen if s.startswith("SELECT") and "JOIN cat." in s][-1]
    assert 'IN (SELECT c."_pid" FROM "patents__application" c' in page and "EXISTS (SELECT 1 FROM \"patents__application\"" not in page
    assert 'li."prior" DESC' in page and '(li."prior" IS NULL)' not in page   # NULLs come last in a descending order already


def test_a_default_order_page_with_a_broad_lapse_criterion_walks_the_stored_group(client, user_key, lapse_env, monkeypatch):
    _, key, _ = user_key
    write_stored(lapse_env)
    rows = stored_rows(lapse_env)
    seen = []
    real = LapseSQLiteSearch._run

    def spy(self, sql, params, *a, **k):
        seen.append(sql)
        return real(self, sql, params, *a, **k)
    monkeypatch.setattr(LapseSQLiteSearch, "_run", spy)
    every = sorted({r["expiry_status"] for r in rows.values()})   # a criterion the value counts call broad
    q = {"lapse.expiry_status": every}
    want = sorted(rows)   # every patent, in patent_id order (as text)
    seen_ids, after = [], None
    for _ in range(10):
        o = {"size": 3} if after is None else {"size": 3, "after": after}
        ids, total = _ids(_get(client, key, q, ["patent_id"], None, o))
        if not ids:
            break
        seen_ids += ids
        after = [ids[-1]]
    assert seen_ids == want and total == len(want)
    pages = [s for s in seen if s.startswith("SELECT") and "LIMIT" in s]
    assert pages and all(s.split(" FROM ", 1)[1].startswith('cat."lapse_index" li CROSS JOIN "patents" m') for s in pages)
    assert all('ORDER BY li."patent_id" ASC LIMIT' in s for s in pages)
    # a descending default order walks the group backwards
    ids, _ = _ids(_get(client, key, q, ["patent_id"], [{"patent_id": "desc"}], {"size": 100}))
    assert ids == want[::-1]
    # a criterion of another group whose breadth the counts do not give (here a filing date): the usual plan
    seen.clear()
    ids, _ = _ids(_get(client, key, {"_and": [q, {"application.filing_date": "2015-03-20"}]}, ["patent_id"]))
    assert ids == ["10000364"]
    assert [s for s in seen if s.startswith("SELECT") and "LIMIT" in s][-1].split(" FROM ", 1)[1].startswith('"patents" m')
    # a lapse criterion under the breadth that calls it broad: the usual plan
    monkeypatch.setattr(Translator, "DENSE_NESTED", 1.01)
    seen.clear()
    ids, _ = _ids(_get(client, key, q, ["patent_id"], None, {"size": 100}))
    assert ids == want
    assert [s for s in seen if s.startswith("SELECT") and "LIMIT" in s][-1].split(" FROM ", 1)[1].startswith('"patents" m')


# ------------------------------------------------------------------ what stays refused

def test_without_the_stored_tables_q_and_s_on_the_group_answer_400(client, user_key, lapse_env):
    _, key, _ = user_key
    r = _get(client, key, {"lapse.expiry_status": "active"}, ["patent_id"])
    assert r.status_code == 400 and r["X-Status-Reason-Code"] == "ERR_Q" and "returned with f only" in r["X-Status-Reason"]
    r = _get(client, key, {"patent_id": "8087108"}, ["patent_id"], [{"lapse.expiry_date_estimated": "asc"}])
    assert r.status_code == 400 and r["X-Status-Reason-Code"] == "ERR_Q" and "returned with f only" in r["X-Status-Reason"]


def test_the_f_only_fields_stay_f_only(client, user_key, lapse_env):
    _, key, _ = user_key
    write_stored(lapse_env)
    for field in ("expiry_basis", "reinstatement_possible", "fwd_early", "fwd_late", "data_version", "fee_windows"):
        r = _get(client, key, {f"lapse.{field}": "x"}, ["patent_id"])
        assert r.status_code == 400 and r["X-Status-Reason-Code"] == "ERR_Q", (field, r.status_code)
        assert f"lapse.{field} is returned with f only" in r["X-Status-Reason"], r["X-Status-Reason"]
        r = _get(client, key, {"patent_id": "8087108"}, ["patent_id"], [{f"lapse.{field}": "asc"}])
        assert r.status_code == 400, (field, r.status_code)
    r = _get(client, key, {"patent_id": "8087108"}, ["patent_id"], [{"lapse": "asc"}])
    assert r.status_code == 400 and r["X-Status-Reason-Code"] == "ERR_Q"
