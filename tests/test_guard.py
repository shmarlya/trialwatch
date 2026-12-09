"""The agent guardrails (tools/guard/, CLAUDE.md): the rules decide as documented, the repo passes them, and
the hooks answer Claude Code in the shape it reads."""

import importlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
GUARD = ROOT / "tools" / "guard"


# tools/guard is a folder of scripts, not a package: its modules import each other by bare name ("rules")
if str(GUARD) not in sys.path:
    sys.path.insert(0, str(GUARD))
rules = importlib.import_module("rules")


def run_hook(event_name: str, event: dict) -> dict | None:
    run = subprocess.run(
        [sys.executable, str(GUARD / "hook.py"), event_name],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=True,
    )
    if not run.stdout.strip():
        return None
    return json.loads(run.stdout)


# --- the repo passes its own rules -------------------------------------------------------------


def test_every_tracked_file_passes_the_file_rules():
    run = subprocess.run([sys.executable, str(GUARD / "check.py"), "--all"], capture_output=True, text=True, cwd=ROOT)
    assert run.returncode == 0, run.stdout


def test_settings_run_the_hooks():
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
    events = settings["hooks"]
    for name in ("PreToolUse", "PostToolUse", "Stop"):
        assert name in events, name
    commands = []
    for groups in events.values():
        for group in groups:
            for hook in group["hooks"]:
                commands.append(hook["command"])
    for command in commands:
        assert "tools/guard/hook.py" in command


# --- file rules --------------------------------------------------------------------------------


def test_sql_outside_db_is_found_and_db_may_hold_it():
    line = 'conn.execute("SELECT 1")\n'
    assert rules.sql_outside_db("src/trialwatch/checks/ask.py", line)
    assert not rules.sql_outside_db("src/trialwatch/db/core.py", line)
    assert not rules.sql_outside_db("tests/test_db.py", line)


def test_model_calls_only_in_the_gateway():
    text = "import anthropic\nclient.beta.messages.create(**request)\n"
    assert len(rules.model_calls_outside_gateway("src/trialwatch/checks/ask.py", text)) == 2
    assert not rules.model_calls_outside_gateway("src/trialwatch/llm.py", text)
    assert not rules.model_calls_outside_gateway("src/trialwatch/llm/call.py", text)
    # the worker may import the SDK for its error types, but not call the model
    findings = rules.model_calls_outside_gateway("src/trialwatch/jobs/worker.py", text)
    assert len(findings) == 1
    assert "messages.create" in findings[0].message


def test_a_change_may_not_add_skip_markers():
    before = "def test_one():\n    pass\n"
    after = "import pytest\n\n@pytest.mark.skip\ndef test_one():\n    pass\n"
    assert rules.new_skip_markers("tests/test_x.py", after, before)
    assert not rules.new_skip_markers("tests/test_x.py", after, after)
    assert not rules.new_skip_markers("src/trialwatch/x.py", after, before)


# --- edits, reads, commands and fetches --------------------------------------------------------


def test_protected_files():
    assert rules.edit_decision(str(ROOT / "data/gold/bruckner/2026-03-16/items.jsonl")).decision == "deny"
    assert rules.edit_decision(str(ROOT / "evals/baselines/gold-short.json")).decision == "deny"
    assert rules.edit_decision(str(ROOT / ".env")).decision == "deny"
    assert rules.edit_decision(str(ROOT / "uv.lock")).decision == "deny"
    assert rules.edit_decision(str(ROOT / "tools/guard/rules.py")).decision == "ask"
    assert rules.edit_decision(str(ROOT / "src/trialwatch/llm.py")) is None
    assert rules.edit_decision(str(ROOT / ".env.example")) is None
    assert rules.read_decision(str(ROOT / ".env")).decision == "deny"
    assert rules.read_decision(str(ROOT / "README.md")) is None


def test_applied_migrations_are_not_edited(tmp_path):
    migration = "db/migrations/20261121120000_init.sql"
    if not rules.on_main(migration):
        # a shallow clone without main can't tell an applied migration from a new one
        return
    assert rules.edit_decision(str(ROOT / migration)).decision == "deny"
    assert rules.edit_decision(str(ROOT / "db/migrations/29990101000000_new.sql")) is None


def test_commands():
    denied = [
        "git push --force origin main",
        "git push -f",
        "git commit --no-verify -m x",
        "docker compose down -v",
        "dropdb trialwatch",
        "psql -c 'DROP TABLE core.trial'",
        "uv run pytest --deselect tests/test_x.py::test_one",
        "uv run pytest -k 'not slow'",
        "printenv",
        "cat .env",
        "rm -rf /",
        "rm -rf ~/projects",
        "rm -rf ../other",
        "psql postgresql://user:secret@db.example.com:5432/trialwatch",
    ]
    for command in denied:
        decision = rules.bash_decision(command, "feature", ROOT)
        assert decision is not None and decision.decision == "deny", command
    asked = [
        "uv add requests",
        "pip install requests",
        "git reset --hard HEAD~1",
        "uv run trialwatch check evidence --limit 5",
        "curl https://api.anthropic.com/v1/messages",
    ]
    for command in asked:
        decision = rules.bash_decision(command, "feature", ROOT)
        assert decision is not None and decision.decision == "ask", command
    allowed = [
        "uv run pytest -q tests/test_guard.py",
        "uv run pytest -k test_commands",
        "git push --force-with-lease origin feature",
        "git commit -m 'feat: x'",
        "rm -rf build site",
        "psql postgresql://trialwatch:trialwatch@localhost:5432/trialwatch -c 'select 1'",
        "uv run ruff check",
    ]
    for command in allowed:
        assert rules.bash_decision(command, "feature", ROOT) is None, command
    assert rules.bash_decision("git commit -m x", "main", ROOT).decision == "deny"


def test_fetches():
    assert rules.fetch_decision("https://code.claude.com/docs/en/hooks") is None
    assert rules.fetch_decision("https://euclinicaltrials.eu/ctis-public/view/2023-1") is None
    assert rules.fetch_decision("https://example.com/page").decision == "ask"


# --- tool output -------------------------------------------------------------------------------


def test_secrets_exposed_in_output():
    assert rules.exposed_kinds("key: sk-ant-api03-" + "a" * 40) == ["an Anthropic API key"]
    assert rules.exposed_kinds("postgresql://u:p4ss@prod.example.com/db") == ["a database password"]
    assert rules.exposed_kinds("postgresql://trialwatch:trialwatch@localhost:5432/trialwatch") == []
    assert rules.exposed_kinds("nothing to see") == []


def test_pytest_outcome():
    passed = rules.pytest_outcome("....\n4 passed, 1 skipped in 0.52s\n")
    assert passed.passed
    failed = rules.pytest_outcome(
        "FAILED tests/test_x.py::test_one - assert 1 == 2\n===== 1 failed, 3 passed in 1.10s =====\n"
    )
    assert not failed.passed
    assert failed.failed == ["tests/test_x.py::test_one"]
    assert rules.pytest_outcome("ERROR: file or directory not found") is None


# --- the hooks, end to end ---------------------------------------------------------------------


def test_pre_tool_hook_denies_in_claude_codes_shape():
    event = {
        "session_id": "test-guard",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "git push --force"},
    }
    answer = run_hook("pre-tool", event)
    output = answer["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    allowed = {
        "session_id": "test-guard",
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "uv run ruff check"},
    }
    assert run_hook("pre-tool", allowed) is None


def test_post_tool_hook_blocks_a_secret_in_output():
    event = {
        "session_id": "test-guard",
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cat somewhere"},
        "tool_response": {"stdout": "sk-ant-api03-" + "b" * 40, "stderr": ""},
    }
    answer = run_hook("post-tool", event)
    assert answer["decision"] == "block"
    assert "sk-ant" not in answer["reason"]


def test_stop_hook_wants_tests_after_a_code_edit():
    session = "test-guard-stop"
    state = ROOT / ".claude" / "state" / f"{session}.json"
    edit = {
        "session_id": session,
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(ROOT / "tools/guard/rules.py")},
        "tool_response": {},
    }
    try:
        run_hook("post-tool", edit)
        stop = {"session_id": session, "hook_event_name": "Stop", "stop_hook_active": False}
        answer = run_hook("stop", stop)
        assert answer["decision"] == "block"
        assert "uv run pytest" in answer["reason"]
        tests = {
            "session_id": session,
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "uv run pytest -q tests/test_guard.py"},
            "tool_response": {"stdout": "12 passed in 0.40s", "stderr": ""},
        }
        run_hook("post-tool", tests)
        answer = run_hook("stop", stop)
        if answer is not None:
            # only ruff may still object, when uv is here and the file breaks a lint rule
            assert "ruff" in answer["reason"]
    finally:
        state.unlink(missing_ok=True)
