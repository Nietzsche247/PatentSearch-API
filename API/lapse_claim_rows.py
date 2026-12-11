"""Release AN (PatentRef 1.31.0): one patent's claim rows as the claim tree, the claim counts, the record page, the brief, the
triage table, the structured similar mode and S1-D read them. A row whose claim_number and normalized text repeat those of the row
just before it (by claim_sequence) is the long text's copy of that claim, not a claim of its own, so it is read once.

Why: PatentsView's g_claims_2020.tsv (its PVGPATTXT file of 2022-10-26) repeats the last claim of every utility patent granted
2020-04-07 to 2020-06-30 (91,249 rows) at claim_sequence n, where USPTO's num_claims is n, and the long-text file in service
carried those copies. lapse_tools/build_text.py drops such rows when the text is built (the same rule), and the patentref
repository's text repair takes them out of the text in service; this module keeps every answer right whatever the text in
service holds. A row with the number of an earlier row and another text, a row with the text of an earlier row under another
number, a row repeating an earlier row that is not the one just before it (fragments of some old reissues) and a row with no
text are read as before.

Every copy read once is named in the answer that read it: the claim tree's patent flag repeated_claim_row (FLAG) with the copy's
claim number, its claim_sequence and the claim_sequence of the row it repeats (same_as_sequence), and the same entries in the
claim counts answer's flags. Standard library only.
"""
import re

FLAG = "repeated_claim_row"
_NUMBER = re.compile(r"0*(\d+)(?:\.0+)?")


def norm_text(text):
    """A claim text as the rule compares it: each run of white space as one space, none at either end."""
    return " ".join(text.split()) if text else ""


def _number(v):
    """The claim number as claimgraph reads the claim_number field (00020 is 20), else the field as it is."""
    s = str(v if v is not None else "").strip().strip('"')
    m = _NUMBER.fullmatch(s)
    return int(m.group(1)) if m else s


def _sequence(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return v


def read_once(rows, text=None, number_at=4, text_at=2, sequence_at=1):
    """(the rows to read, the copies left out) of one patent's claim rows, taken in the order given (the claim tree's reads
    order them by claim_sequence). A row is left out when the row just before it has the same claim_number (the field as
    stored) and the same normalized text (norm_text of text(row[text_at]), text being the reader's own conversion of the stored
    value). A repeat of an earlier row that is not the one just before it is read as before: PatentsView cut some old reissues'
    claims at a number inside their text, so one fragment comes again in several claims. A row with no text is never a copy.
    Each copy left out: {"code": FLAG, "number", "sequence", "same_as_sequence"}. The default places are those of the claim
    tree's reads: patent_id, claim_sequence, claim_text, claim_dependent, claim_number, exemplary."""
    conv = text or (lambda v: v if isinstance(v, str) else ("" if v is None else str(v)))
    prev, prev_key, kept, copies = None, None, [], []
    for r in rows:
        t = norm_text(conv(r[text_at]))
        key = (str(r[number_at] if r[number_at] is not None else "").strip(), t) if t else None
        if key is not None and key == prev_key:
            copies.append({"code": FLAG, "number": _number(r[number_at]), "sequence": _sequence(r[sequence_at]),
                           "same_as_sequence": _sequence(prev[sequence_at])})
        else:
            kept.append(r)
        prev, prev_key = r, key
    return kept, copies


def flag_tree(graph, copies):
    """The claim tree with one patent flag per copy read once, numbered after claimgraph's own patent flags (flag_id
    US<patent_id>-f<k>) and tied to the patent by a has_flag relation, as claimgraph ties its own patent flags. Returns the
    tree (changed in place)."""
    pfx = graph["patent_unit_id"]
    for c in copies:
        f = dict(c)
        f["flag_id"] = f"{pfx}-f{len(graph['flags']) + 1}"
        graph["flags"].append(f)
        graph["relations"].append({"src": pfx, "rel": "has_flag", "dst": f["flag_id"]})
    return graph


__all__ = ["FLAG", "norm_text", "read_once", "flag_tree"]
