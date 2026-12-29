"""Release AP (PatentRef 1.34.0): Privacy Policy beta-5 (patentref docs/legal/privacy.md, CHANGES-beta-5.md) writes
`Effective: {{posted}}`, so it is in force on the day the deploy records, and the waitlist and the sign-up count per campaign
code, which act only while the served policy is beta-4 or later and in force (lapse_accounts/legal.py in_force), stay on
through the deploy: before the deploy records the day, on that day and after it. The text is the patentref checkout's
(LAPSE_REPO_DIR); the test is skipped without one.

  python -m pytest lapse_accounts/tests/test_ap_privacy_beta5.py -q -p no:cacheprovider -p no:django
"""
import os
from datetime import date, timedelta
from pathlib import Path

import pytest
from django.conf import settings

from lapse_accounts import legal, sources, waitlist

REPO = os.environ.get("LAPSE_REPO_DIR", "")
REAL = Path(REPO) / "docs" / "legal" / "privacy.md" if REPO else None
D = date(2027, 1, 5)


@pytest.fixture
def docs(tmp_path, monkeypatch):
    if REAL is None or not REAL.exists():
        pytest.skip("no patentref checkout (LAPSE_REPO_DIR)")
    d = tmp_path / "legal"
    d.mkdir()
    (d / "privacy.md").write_text(REAL.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(settings, "LAPSE_LEGAL_DIR", str(d), raising=False)
    monkeypatch.setattr(settings, "LAPSE_LEGAL_POSTED_FILE", str(tmp_path / "data" / "legal_posted.json"), raising=False)
    return d


def test_the_real_beta5_is_in_force_on_the_day_it_is_posted(docs):
    assert "Version: beta-5." in REAL.read_text(encoding="utf-8")
    # before the deploy records the day: dated today and in force today
    for day in (D, D + timedelta(days=3)):
        md = legal.read_doc("privacy", day)
        assert md.split("\n\n")[1].startswith(f"Effective: {day.isoformat()}. Version: beta-5. Controller:")
        assert "{{" not in md
        assert legal.in_force("privacy", 4, today=day) == (True, day)
        assert waitlist.is_open(today=day) == (True, day)
        assert legal.upcoming(today=day) == []          # nothing posted ahead, so no coming-change notice
    # the deploy records the day; from then on the recorded day stands
    got = legal.stamp(today=D)
    assert [(p["name"], p["version"], p["posted"]) for p in got] == [("privacy", "beta-5", D)]
    for day in (D, D + timedelta(days=1), D + timedelta(days=40)):
        assert legal.read_doc("privacy", day).split("\n\n")[1].startswith(f"Effective: {D.isoformat()}. Version: beta-5.")
        assert legal.in_force("privacy", 4, today=day) == (True, D)
        assert legal.in_force("privacy", 5, today=day) == (True, D)
        assert sources.counting(today=day) and waitlist.is_open(today=day)[0]


def test_the_hosted_mcp_paragraph_is_served(client, docs):
    r = client.get("/docs/legal/privacy")
    assert r.status_code == 200
    page = r.content.decode()
    assert "Hosted MCP endpoint." in page and "one-way hash of the address and the day" in page
    md = client.get("/docs/legal/privacy.md").content.decode()
    assert "- Hosted MCP keyless counts (a one-way hash of the IP address and the day, or the MCP session id)" in md
