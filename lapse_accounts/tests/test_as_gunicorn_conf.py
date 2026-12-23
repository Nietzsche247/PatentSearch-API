"""Release AS (PatentRef 1.33.0): the fork's gunicorn.conf.py, which gunicorn reads from the unit's working directory at every
start and every reload (SIGHUP). A file that does not read stops the master at a reload, so it holds plain assignments only.

  python -m pytest lapse_accounts/tests/test_as_gunicorn_conf.py -q -p no:django
"""
import ast
import runpy
from pathlib import Path

import pytest

CONF = Path(__file__).resolve().parent.parent.parent / "gunicorn.conf.py"


def test_the_file_holds_one_plain_setting():
    tree = ast.parse(CONF.read_text(encoding="utf-8"))
    body = [n for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]   # the docstring aside
    assert len(body) == 1 and isinstance(body[0], ast.Assign) and isinstance(body[0].value, ast.Constant)
    assert [t.id for t in body[0].targets] == ["limit_request_line"]
    ns = runpy.run_path(str(CONF))
    assert ns["limit_request_line"] == 8190   # gunicorn's highest; 4,000 characters of English text in ?text= fit
    text = CONF.read_text(encoding="utf-8")
    assert all(ord(c) < 127 for c in text) and "\t" not in text


def test_gunicorn_takes_the_value():
    try:
        from gunicorn.config import Config
    except Exception:  # noqa: BLE001 - gunicorn does not import on Windows (fcntl); the Linux run checks it
        pytest.skip("gunicorn does not import here")
    c = Config()
    c.set("limit_request_line", runpy.run_path(str(CONF))["limit_request_line"])
    assert c.limit_request_line == 8190
