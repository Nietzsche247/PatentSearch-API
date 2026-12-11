"""Release AN (PatentRef 1.31.0): a claim row that repeats the claim_number and text of the row just before it is read once.

The fixtures follow the defect of PatentsView's g_claims_2020.tsv, whose rows repeat the last claim of every utility patent
granted 2020-04-07 to 2020-06-30 (the copy at claim_sequence n, where USPTO's num_claims is n): a repeated last claim that depends
on another, a repeated independent claim (the whole claim set of a one-claim patent, as 10618041), two claims sharing a text under
different numbers (both stay), a repeated number with another text (both stay), a row with no text (never a copy) and patents
without a copy (unchanged).

Checks: lapse_tools/build_text.py's rule (RepeatedClaims) and a build of a small bulk directory (its parsers fork, so that build
runs on Linux); the API's rule (API/lapse_claim_rows.py); the claim tree (the copy read once, the patent flag repeated_claim_row,
claimgraph's own check passing); the claim counts (counts version 2 and the answer's flags); the triage table's facts; the
structured similar mode's keys; S1-D's reads.

  python -m pytest lapse_accounts/tests/test_an_repeated_claims.py -q -p no:cacheprovider -p no:django -o addopts=""
"""
import json
import sqlite3
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

from API import claim_counts, lapse_claim_rows, lapse_structure, lapse_structure_counts, lapse_triage
from API.lapse_claimgraph import claimgraph
from lapse_accounts.tests.conftest import _TMP

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lapse_tools"))
import build_text  # noqa: E402  (the loader's rule, imported from its own folder as build_text.py imports build_sample)

LAST = "10617052"     # made-up claims in the shape of the defect: claim 4 depends on claim 3, and the last row repeats it
ONE = "10618041"      # a one-claim patent whose only claim is repeated
SHARED = "10700001"   # claims 2 and 3 share their text under different numbers: both are claims
RENUM = "10700002"    # claim 2 twice with two different texts: both stay (the rule needs number and text)
PLAIN = "10609123"    # no copy

TEXTS = {
    LAST: ["1. A pump comprising: a housing; an impeller in the housing; and a motor driving the impeller.",
           "2. The pump of claim 1, wherein the housing is steel.",
           "3. A method of pumping water comprising: turning an impeller in a housing; and drawing water through an inlet.",
           "4. The method of claim 3, wherein the water is drawn through a filter."],
    ONE: ["1. A porous ceramic body, comprising: a first end; a second end; and walls between the first end and the second end."],
    SHARED: ["1. A lamp comprising: a base; a stem on the base; and a shade on the stem.",
             "2. The lamp of claim 1, wherein the shade is glass.",
             "2. The lamp of claim 1, wherein the shade is glass."],
    PLAIN: ["1. A valve comprising: a body; a seat in the body; and a disc on the seat.",
            "2. The valve of claim 1, wherein the disc is brass.",
            "3. The valve of claim 1, wherein the seat is rubber."],
}


def rows_of(pid, texts, numbers=None):
    """txt.g_claims rows as the claim tree reads them: patent_id, claim_sequence, claim_text, claim_dependent, claim_number,
    exemplary (claim_number zero-padded, as the long-text file stores it)."""
    nums = numbers or [str(i + 1) for i in range(len(texts))]
    return [(pid, i, t, "", f"{int(n):05d}" if str(n).isdigit() else n, 1 if i == 0 else 0) for i, (t, n) in enumerate(zip(texts, nums))]


def with_copy(pid):
    """The patent's rows with its last row repeated at claim_sequence n, as g_claims_2020.tsv holds them."""
    rows = rows_of(pid, TEXTS[pid])
    p, _seq, t, dep, num, ex = rows[-1]
    return rows + [(p, len(rows), t, dep, num, ex)]


def shared_rows():
    return rows_of(SHARED, TEXTS[SHARED], ["1", "2", "3"])


def renum_rows():
    return rows_of(RENUM, ["1. A cup comprising a wall and a base.", "2. The cup of claim 1, wherein the wall is thin.",
                           "2. The cup of claim 1, wherein the base is round."], ["1", "2", "2"])


# ------------------------------------------------------------------ the loader's rule (lapse_tools/build_text.py)

def keep_all(rows):
    """The loader's two readings of one file: learn every row, settle, then keep or drop each row in the file's order."""
    rule = build_text.RepeatedClaims()
    for r in rows:
        rule.learn(r[0], r[4], r[1], r[2])
    rule.settle()
    kept = [r for r in rows if rule.keep(r[0], r[4], r[1], r[2])]
    return kept, rule


def test_loader_drops_a_repeated_last_claim():
    kept, rule = keep_all(with_copy(LAST))
    assert [r[1] for r in kept] == [0, 1, 2, 3] and rule.dropped == 1
    assert rule.examples == [f"{LAST}-4 (claim 00004, as at sequence 3)"]


def test_loader_drops_a_repeated_independent_claim():
    kept, rule = keep_all(with_copy(ONE))
    assert [r[1] for r in kept] == [0] and rule.dropped == 1


def test_loader_keeps_two_claims_that_share_a_text_under_different_numbers():
    kept, rule = keep_all(shared_rows())
    assert len(kept) == 3 and rule.dropped == 0


def test_loader_keeps_a_repeated_number_with_another_text():
    kept, rule = keep_all(renum_rows())
    assert len(kept) == 3 and rule.dropped == 0


def test_loader_leaves_normal_patents_and_empty_texts_alone():
    rows = rows_of(PLAIN, TEXTS[PLAIN]) + [(PLAIN, 3, "", "", "00004", 0), (PLAIN, 4, None, "", "00004", 0)]
    kept, rule = keep_all(rows)
    assert kept == rows and rule.dropped == 0


def test_loader_compares_white_space_runs_as_one_space():
    rows = rows_of(LAST, TEXTS[LAST])
    p, _s, t, dep, num, ex = rows[-1]
    kept, rule = keep_all(rows + [(p, 4, "  " + t.replace(" ", "\n  ") + " ", dep, num, ex)])
    assert len(kept) == 4 and rule.dropped == 1
    assert build_text.norm_text("  a\n\tb  c ") == "a b c" and build_text.norm_text(None) == ""


def test_loader_does_not_depend_on_the_files_order():
    """g_claims_2017 to g_claims_2021 interleave their patents' rows: the copy may come before the claim it repeats. The row
    with the lower claim_sequence stays wherever it stands, and two patents with the same claim text are each other's
    strangers."""
    rows = with_copy(LAST)
    other = rows_of(PLAIN, TEXTS[LAST][:1])
    shuffled = [rows[4], other[0], rows[2], rows[0], rows[3], rows[1]]
    kept, rule = keep_all(shuffled)
    assert sorted((r[0], r[1]) for r in kept) == sorted([(LAST, s) for s in (0, 1, 2, 3)] + [(PLAIN, 0)])
    assert rule.dropped == 1 and rule.examples == [f"{LAST}-4 (claim 00004, as at sequence 3)"]


FRAGMENTS = [   # PatentsView's reading of RE31403 (1983): claims cut at a number inside their text, one fragment in several claims
    ("RE31403", 0, "1. A sheet of a thickness from", "", "00001", 1), ("RE31403", 1, "0.050 inches to 0.200 inches.", "", "00000", 0),
    ("RE31403", 2, "2. The sheet of claim 1 of a thickness from", "", "00002", 0),
    ("RE31403", 3, "0.050 inches to 0.200 inches.", "", "00000", 0)]


def test_a_repeat_of_a_row_that_is_not_the_one_just_before_it_stays():
    kept, rule = keep_all(FRAGMENTS)
    assert kept == FRAGMENTS and rule.dropped == 0
    assert lapse_claim_rows.read_once(FRAGMENTS) == (FRAGMENTS, [])
    three = rows_of(LAST, TEXTS[LAST]) + [(LAST, 4, TEXTS[LAST][3], "", "00004", 0), (LAST, 5, TEXTS[LAST][3], "", "00004", 0)]
    kept, rule = keep_all(three)                    # the same claim three times in a row: two copies
    assert [r[1] for r in kept] == [0, 1, 2, 3] and rule.dropped == 2
    kept, copies = lapse_claim_rows.read_once(three)
    assert [r[1] for r in kept] == [0, 1, 2, 3] and [(c["sequence"], c["same_as_sequence"]) for c in copies] == [(4, 3), (5, 4)]
    gap = rows_of(LAST, TEXTS[LAST]) + [(LAST, 4, "", "", "00005", 0), (LAST, 5, TEXTS[LAST][3], "", "00004", 0)]
    kept, rule = keep_all(gap)                      # a row without text parts the claim from its repeat
    assert len(kept) == 6 and rule.dropped == 0 and lapse_claim_rows.read_once(gap)[1] == []


def test_loader_leaves_one_uuid_to_the_uuid_rule():
    """Two rows with the same key and the same claim_sequence are one uuid: the uuid rule drops the identical one, not this."""
    rows = rows_of(LAST, TEXTS[LAST])
    kept, rule = keep_all(rows + [rows[-1]])
    assert len(kept) == 5 and rule.dropped == 0


def _zip_tsv(path, header, rows):
    import io
    import zipfile
    buf = io.StringIO()
    buf.write("\t".join(f'"{h}"' for h in header) + "\n")
    for r in rows:
        buf.write("\t".join('"' + str(v).replace('"', '""') + '"' if v is not None else "" for v in r) + "\n")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(path.name.replace(".zip", ""), buf.getvalue())


@pytest.mark.skipif(sys.platform == "win32", reason="build_text.py's parsers fork (multiprocessing's fork start method)")
def test_a_build_drops_exactly_the_repeated_rows_and_records_them():
    bulk, esdl = _TMP / "an_text_bulk", _TMP / "an_esdl"
    bulk.mkdir(parents=True, exist_ok=True)
    from lapse_accounts.tests.test_long_text import make_esdl
    make_esdl(esdl)
    ids = [LAST, ONE, SHARED, RENUM, PLAIN]
    _zip_tsv(bulk / "g_patent.tsv.zip", ["patent_id", "patent_type", "patent_date", "patent_title", "wipo_kind", "num_claims", "withdrawn",
                                        "filename"], [(p, "utility", "2020-04-14", "t", "B2", 1, 0, "x") for p in ids])
    last = with_copy(LAST)
    rows = [last[4]] + with_copy(ONE) + last[:4] + shared_rows() + renum_rows() + rows_of(PLAIN, TEXTS[PLAIN])   # a copy before its claim
    _zip_tsv(bulk / "g_claims_2020.tsv.zip", ["patent_id", "claim_sequence", "claim_text", "dependent", "claim_number", "exemplary"],
             [(p, s, t, d, n, e) for p, s, t, d, n, e in rows])
    _zip_tsv(bulk / "g_claims_2019.tsv.zip", ["patent_id", "claim_sequence", "claim_text", "dependent", "claim_number", "exemplary"],
             rows_of("10500000", ["1. A hinge comprising a pin."]))   # an orphan file: no copy, its patent not granted here
    out = _TMP / "an_text.db"
    r = subprocess.run([sys.executable, str(ROOT / "lapse_tools" / "build_text.py"), "--bulk", str(bulk), "--out", str(out),
                        "--es-data-load", str(esdl), "--workers", "2", "--only", "g_claims"], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "g_claims_2020.tsv.zip: 14 rows, 0 orphans dropped, 14 inserted, 2 repeated claim rows dropped" in r.stdout, r.stdout
    assert "g_claims: 2 repeated claim rows dropped (g_claims_2020.tsv.zip 2;" in r.stdout, r.stdout
    con = sqlite3.connect(str(out))
    got = {}
    for pid, seq, num, blob in con.execute("SELECT patent_id, claim_sequence, claim_number, claim_text FROM g_claims ORDER BY patent_id, claim_sequence"):
        got.setdefault(pid, []).append((seq, num, zlib.decompress(blob).decode("utf-8")))
    assert [s for s, _, _ in got[LAST]] == [0, 1, 2, 3] and [s for s, _, _ in got[ONE]] == [0]
    assert len(got[SHARED]) == 3 and len(got[RENUM]) == 3 and len(got[PLAIN]) == 3
    b = dict(con.execute("SELECT k, v FROM _lapse_build"))
    rep = json.loads(b["repeated_claims"])
    assert rep["g_claims"] == 2 and rep["files"] == {"g_claims_2020.tsv.zip": 2} and len(rep["examples"]) == 2
    assert json.loads(b["row_counts"])["g_claims"] == 14
    src = {s["file"]: s for s in json.loads(b["sources"])}
    assert src["g_claims_2020.tsv.zip"]["repeated_claims"] == 2 and src["g_claims_2019.tsv.zip"]["repeated_claims"] == 0
    # the FTS row of a dropped copy was never written: a word of the repeated claim finds its one row per patent
    hits = con.execute("SELECT rowid FROM fts_g_claims WHERE fts_g_claims MATCH 'filter'").fetchall()
    assert len(hits) == 1
    con.close()


# ------------------------------------------------------------------ the API's rule (API/lapse_claim_rows.py)

def test_read_once_names_each_copy():
    kept, copies = lapse_claim_rows.read_once(with_copy(LAST))
    assert [r[1] for r in kept] == [0, 1, 2, 3]
    assert copies == [{"code": "repeated_claim_row", "number": 4, "sequence": 4, "same_as_sequence": 3}]
    kept, copies = lapse_claim_rows.read_once(with_copy(ONE))
    assert [r[1] for r in kept] == [0] and copies[0]["number"] == 1 and copies[0]["same_as_sequence"] == 0


def test_read_once_keeps_claims_of_their_own():
    for rows in (shared_rows(), renum_rows(), rows_of(PLAIN, TEXTS[PLAIN])):
        kept, copies = lapse_claim_rows.read_once(rows)
        assert kept == rows and copies == []


def test_read_once_reads_compressed_text_through_the_readers_conversion():
    rows = [(p, s, zlib.compress(t.encode("utf-8"), 6), d, n, e) for p, s, t, d, n, e in with_copy(LAST)]
    kept, copies = lapse_claim_rows.read_once(rows, text=claim_counts.text_of)
    assert len(kept) == 4 and len(copies) == 1


# ------------------------------------------------------------------ the claim tree, the counts, the triage table, similar, S1-D

def tree(pid, rows):
    body, problems = lapse_structure.tree_answer(pid, rows, "20261208.1", "20261208.2", "2026-12-08")
    assert problems == [] and body is not None
    return body


def test_the_claim_tree_reads_the_copy_once_and_flags_it():
    body = tree(LAST, with_copy(LAST))
    assert [c["number"] for c in body["claims"]] == [1, 2, 3, 4]
    assert [c["claim_id"] for c in body["claims"]] == [f"US{LAST}-c{n}" for n in (1, 2, 3, 4)]   # no -s4 claim
    assert [c["number"] for c in body["claims"] if c["independent"]] == [1, 3]
    flags = [f for f in body["flags"] if f["code"] == "repeated_claim_row"]
    assert flags == [{"code": "repeated_claim_row", "number": 4, "sequence": 4, "same_as_sequence": 3,
                      "flag_id": flags[0]["flag_id"]}]
    assert flags[0]["flag_id"].startswith(f"US{LAST}-f")
    assert {"src": f"US{LAST}", "rel": "has_flag", "dst": flags[0]["flag_id"]} in body["relations"]
    assert claimgraph.validate_patent(body) == []
    one = tree(ONE, with_copy(ONE))
    assert len(one["claims"]) == 1 and one["claims"][0]["independent"]
    assert [f["number"] for f in one["flags"] if f["code"] == "repeated_claim_row"] == [1]


def test_a_tree_without_a_copy_is_claimgraphs_own():
    rows = rows_of(PLAIN, TEXTS[PLAIN])
    body = tree(PLAIN, rows)
    own = claimgraph.build_patent(PLAIN, lapse_structure.claim_rows(rows))
    assert body["claims"] == own["claims"] and body["flags"] == own["flags"] and body["relations"] == own["relations"]


def test_the_counts_count_the_copy_once_and_name_it():
    assert claim_counts.COUNTS_VERSION == "2"
    pc, per, problems = claim_counts.counts_from_rows(LAST, with_copy(LAST))
    assert problems == [] and (pc["claims"], pc["independent_claims"], pc["dependent_claims"]) == (4, 2, 2)
    assert [c["sequence"] for c in per] == [0, 1, 2, 3]
    plain, _, _ = claim_counts.counts_from_rows(LAST, rows_of(LAST, TEXTS[LAST]))
    assert pc == plain                                   # words, characters and every other count without the copy
    pc1, _, _ = claim_counts.counts_from_rows(ONE, with_copy(ONE))
    assert (pc1["claims"], pc1["independent_claims"], pc1["dependent_claims"]) == (1, 1, 0)
    assert claim_counts.flags(with_copy(ONE)) == [{"code": "repeated_claim_row", "number": 1, "sequence": 1, "same_as_sequence": 0}]
    assert claim_counts.flags(rows_of(PLAIN, TEXTS[PLAIN])) == []
    pcs, _, _ = claim_counts.counts_from_rows(SHARED, shared_rows())
    assert pcs["claims"] == 3


def test_the_counts_answer_carries_the_flags():
    body, problems = lapse_structure_counts.counts_answer(LAST, with_copy(LAST), "20261208.1", "20261208.2", "2026-12-08")
    assert problems == [] and body["counts_version"] == "2" and body["counts"]["claims"] == 4
    assert body["flags"] == [{"code": "repeated_claim_row", "number": 4, "sequence": 4, "same_as_sequence": 3}]
    body, _ = lapse_structure_counts.counts_answer(PLAIN, rows_of(PLAIN, TEXTS[PLAIN]), "20261208.1", "20261208.2", "2026-12-08")
    assert body["flags"] == [] and body["counts"]["claims"] == 3


def test_the_triage_table_reads_the_copy_once():
    facts = lapse_triage.patent_facts(LAST, with_copy(LAST))
    assert facts is not None and facts["claims"] == 4 and facts["independent"] == [1, 3]
    assert lapse_triage.patent_facts(ONE, with_copy(ONE))["claims"] == 1


def test_the_structured_similar_mode_reads_the_same_keys():
    from API import lapse_similar_structured as sim
    assert sim.patent_keys(LAST, with_copy(LAST)) == sim.patent_keys(LAST, rows_of(LAST, TEXTS[LAST]))


def test_s1d_reads_the_copy_once():
    from API import lapse_structure_s1d as s1d_view
    con = sqlite3.connect(":memory:")
    con.execute("ATTACH DATABASE ':memory:' AS txt")
    con.execute("CREATE TABLE txt.g_claims(patent_id TEXT, claim_sequence INTEGER, claim_text BLOB, claim_dependent TEXT, "
                "claim_number TEXT, exemplary INTEGER)")
    con.execute("CREATE TABLE txt.g_brf_sum_texts(patent_id TEXT, summary_text BLOB)")
    con.execute("CREATE TABLE txt.g_detail_desc_texts(patent_id TEXT, description_text BLOB)")
    for p, s, t, d, n, e in with_copy(LAST):
        con.execute("INSERT INTO txt.g_claims VALUES (?,?,?,?,?,?)", (p, s, zlib.compress(t.encode("utf-8"), 6), d, n, e))
    rows, sums, descs = s1d_view.Texts(con).patent(LAST)
    assert [r[1] for r in rows] == ["0", "1", "2", "3"] and sums == [] and descs == []
