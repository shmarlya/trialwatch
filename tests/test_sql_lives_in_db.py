"""All SQL lives in trialwatch.db (one module per schema); the rest of the code calls its functions."""

import importlib
import sys
from pathlib import Path

SRC = Path(__file__).parent.parent / "src" / "trialwatch"
ROOT = SRC.parent.parent
GUARD = ROOT / "tools" / "guard"

# The rule lives in the agent guard (tools/guard/rules.py), so hooks, pre-commit and CI share one regex
if str(GUARD) not in sys.path:
    sys.path.insert(0, str(GUARD))
rules = importlib.import_module("rules")
SQL = rules.SQL


def test_no_sql_outside_the_db_package():
    found = []
    for path in SRC.rglob("*.py"):
        relative = path.relative_to(ROOT).as_posix()
        for finding in rules.sql_outside_db(relative, path.read_text()):
            found.append(finding.message)
    assert not found, "SQL outside trialwatch/db/:\n" + "\n".join(found)


def test_the_check_finds_sql_text_and_sql_calls():
    for line in ('conn.execute("SELECT 1")', "query = 'select id from core.trial'", '" UPDATE core.file SET',
                 'text = "COPY core.page FROM STDIN"', "with cur.copy(statement) as copy:"):
        assert SQL.search(line), line
    for line in ('fetched.warnings[f"copy {uuid}"] = message', 'label = "selected trials"'):
        assert not SQL.search(line), line
