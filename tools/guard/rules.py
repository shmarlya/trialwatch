"""The guard's rules: the checks a coding agent, a person and CI all get the same answer from.

Every rule is a plain function of its input (a path, a file's text, a shell command, a tool's output) and
returns what it found; nothing here reads stdin or prints. tools/guard/hook.py runs them for Claude Code's
hooks (.claude/settings.json), tools/guard/check.py for pre-commit and CI. See CLAUDE.md for the rules in
plain words.
"""

# Hooks run with whatever python3 the machine has (macOS ships 3.9): keep annotations unevaluated
from __future__ import annotations

import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGE = "src/trialwatch/"


@dataclass(frozen=True)
class Finding:
    """One broken rule: which rule, and what to do about it (the agent reads this line)."""

    rule: str
    message: str


@dataclass(frozen=True)
class Decision:
    """What a hook answers before a tool runs: "deny" or "ask", and why."""

    decision: str
    reason: str


# --- paths -------------------------------------------------------------------------------------


def relative_path(path_text: str, root: Path = ROOT) -> str | None:
    """A path as the repo names it (src/trialwatch/llm.py), or None when it is outside the repo."""
    path = Path(path_text)
    if not path.is_absolute():
        path = root / path
    try:
        relative = path.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return relative.as_posix()


def git_text(revision: str, relative: str, root: Path = ROOT) -> str | None:
    """A file's text at a git revision, or None when it is not there (or git can't tell)."""
    try:
        shown = subprocess.run(
            ["git", "show", f"{revision}:{relative}"], cwd=root, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if shown.returncode != 0:
        return None
    return shown.stdout


def on_main(relative: str, root: Path = ROOT) -> bool:
    """Whether the file is on main: origin/main when this clone has it, else the local main."""
    for revision in ("origin/main", "main"):
        if git_text(revision, relative, root) is not None:
            return True
    return False


def current_branch(root: Path = ROOT) -> str | None:
    try:
        shown = subprocess.run(
            ["git", "branch", "--show-current"], cwd=root, capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if shown.returncode != 0:
        return None
    return shown.stdout.strip()


# --- what a file may contain -------------------------------------------------------------------

# Running SQL, or SQL text itself: a statement keyword at the start of a string. COPY only in capitals: in
# lower case it is a plain word too (e.g. the warning about a file copy, "copy <uuid>")
SQL = re.compile(
    r"\.execute\(|\.executemany\(|\.copy\(|\.cursor\(|[\"'](?:\s*)(?:(?i:SELECT|INSERT|UPDATE|DELETE|WITH|CREATE)|COPY)\s"
)


def sql_outside_db(relative: str, text: str) -> list[Finding]:
    """All SQL lives in trialwatch.db (one module per schema); the rest of the code calls its functions."""
    if not relative.startswith(PACKAGE) or not relative.endswith(".py"):
        return []
    if relative.startswith(PACKAGE + "db/"):
        return []
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        if SQL.search(line):
            message = (
                f"{relative}:{number}: SQL outside src/trialwatch/db/ ({line.strip()[:80]}). Put the query in a "
                "function in the db module for its schema and call that."
            )
            findings.append(Finding("sql-outside-db", message))
    return findings


# Using Anthropic's SDK: importing it, or sending a request (messages.create, a batch, counting tokens)
MODEL_CALL = re.compile(
    r"^\s*import anthropic\b|^\s*from anthropic\b|\bmessages\.(?:create|stream|parse|count_tokens|batches)\b"
)
# The model gateway: the one place TrialWatch talks to Anthropic (guide item S1 makes it a package)
GATEWAY = ("src/trialwatch/llm.py", "src/trialwatch/llm/")
# Files allowed to import the SDK for something other than a call, and why. Shrink this list, never grow it
# without a reason a reviewer accepts.
GATEWAY_EXCEPTIONS = {
    # the SDK's error classes, to tell a batch Anthropic no longer has from a passing error
    "src/trialwatch/jobs/worker.py": "anthropic error types for BATCH_GONE",
}


def model_calls_outside_gateway(relative: str, text: str) -> list[Finding]:
    """Every model call goes through trialwatch.llm, which prices, records and traces it."""
    if not relative.startswith(PACKAGE) or not relative.endswith(".py"):
        return []
    for gateway in GATEWAY:
        if relative == gateway or (gateway.endswith("/") and relative.startswith(gateway)):
            return []
    exception = relative in GATEWAY_EXCEPTIONS
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not MODEL_CALL.search(line):
            continue
        if exception and "messages." not in line:
            continue
        message = (
            f"{relative}:{number}: Anthropic SDK used outside the model gateway ({line.strip()[:80]}). Call "
            "trialwatch.llm (llm.call, llm.submit_batch) so the call is priced, recorded and traced."
        )
        findings.append(Finding("model-call-outside-gateway", message))
    return findings


SKIP_MARKER = re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.(?:skip|xfail|importorskip)\(")


def count_skip_markers(text: str) -> int:
    count = 0
    for line in text.splitlines():
        if SKIP_MARKER.search(line):
            count += 1
    return count


def new_skip_markers(relative: str, text: str, before: str | None) -> list[Finding]:
    """A test is fixed, not skipped: a change may not add skip or xfail markers to tests/."""
    if not relative.startswith("tests/") or not relative.endswith(".py"):
        return []
    before_count = 0
    if before is not None:
        before_count = count_skip_markers(before)
    after_count = count_skip_markers(text)
    if after_count <= before_count:
        return []
    message = (
        f"{relative}: adds {after_count - before_count} skip or xfail marker(s). Fix the code or the test "
        "instead; a skip that is really needed is added by a person."
    )
    return [Finding("new-skip-marker", message)]


def file_findings(relative: str, text: str, before: str | None) -> list[Finding]:
    """Every rule on what a file may contain. `before` is its text at the base revision (None: new)."""
    findings = []
    for finding in sql_outside_db(relative, text):
        findings.append(finding)
    for finding in model_calls_outside_gateway(relative, text):
        findings.append(finding)
    for finding in new_skip_markers(relative, text, before):
        findings.append(finding)
    return findings


# Files whose change sends different requests to the model: the eval-short gate in CI must judge them
MODEL_REQUEST_FILES = (
    "src/trialwatch/checks/prompts/",
    "src/trialwatch/checks/configs/",
    "src/trialwatch/checks/requirement_sets/",
    "src/trialwatch/search/configs/",
    "src/trialwatch/prices.json",
)


def changes_model_requests(relative: str) -> bool:
    for prefix in MODEL_REQUEST_FILES:
        if relative.startswith(prefix):
            return True
    return False


# --- which files an agent may change or read ---------------------------------------------------

# Hand-checked gold answers and the accepted eval results: changed by the gold workflow or a person only
READ_ONLY = ("data/gold/", "data/bruckner/", "evals/baselines/", "evals/gates/")
SECRET_NAMES = (".env",)
SECRET_SUFFIXES = (".pem", ".key", ".p12")


def is_secret_file(path_text: str) -> bool:
    name = Path(path_text).name
    if name in SECRET_NAMES:
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    if name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return True
    for suffix in SECRET_SUFFIXES:
        if name.endswith(suffix):
            return True
    return False


def edit_decision(path_text: str, root: Path = ROOT) -> Decision | None:
    """Whether an agent may write this file: None when it may."""
    if is_secret_file(path_text):
        return Decision("deny", f"{path_text} holds secrets: agents never write it. Ask the person to change it.")
    relative = relative_path(path_text, root)
    if relative is None:
        return None
    for prefix in READ_ONLY:
        if relative.startswith(prefix):
            reason = (
                f"{relative} is gold data or an accepted eval result: it changes only through the gold workflow "
                "or a person, never in an agent's edit."
            )
            return Decision("deny", reason)
    if relative.startswith("db/migrations/") and on_main(relative, root):
        reason = (
            f"{relative} is an applied migration (it is on main): never edit it. Add a new migration "
            "(dbmate new <name>) and update db/schema.sql."
        )
        return Decision("deny", reason)
    if relative == "uv.lock":
        return Decision("deny", "uv.lock is written by uv only: change dependencies with uv add / uv remove.")
    if relative == ".claude/settings.json" or relative.startswith("tools/guard/") or relative == "CLAUDE.md":
        return Decision("ask", f"{relative} is part of the agent guardrails: a person approves changes to it.")
    return None


def read_decision(path_text: str) -> Decision | None:
    if is_secret_file(path_text):
        return Decision("deny", f"{path_text} holds secrets: agents never read it.")
    return None


# --- shell commands ----------------------------------------------------------------------------

# Hosts a database URL may name from an agent's shell: this machine or the compose service
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "db", "postgres", "")
DATABASE_URL = re.compile(r"postgres(?:ql)?://[^\s'\"]+")

DENIED_COMMANDS = (
    (
        re.compile(r"\bgit\s+push\b.*(?:\s--force(?!-with-lease)\b|\s-f\b)"),
        "a force push rewrites shared history: push normally, or use --force-with-lease on your own branch",
    ),
    (re.compile(r"--no-verify\b"), "--no-verify skips the pre-commit checks: fix what they report instead"),
    (re.compile(r"\bdocker\s+compose\b.*\bdown\b.*(?:\s-v\b|--volumes\b)"), "this deletes the database volume"),
    (re.compile(r"\bdocker\s+volume\s+(?:rm|prune)\b"), "this deletes Docker volumes (the database's among them)"),
    (re.compile(r"\bdropdb\b"), "this deletes a database"),
    (
        re.compile(r"\bpsql\b.*\b(?:DROP\s+(?:TABLE|SCHEMA|DATABASE)|TRUNCATE)\b", re.IGNORECASE),
        "this deletes data: a schema change is a new migration",
    ),
    (
        re.compile(r"\bpytest\b.*(?:--deselect\b|\s-k\s*[\"']?\s*not\b)"),
        "this leaves tests out: a green run must cover every test the change touches",
    ),
    (re.compile(r"(?:^|[;&|]\s*)(?:printenv|env)\s*(?:$|[;&|])"), "this prints every secret in the environment"),
)

ASKED_COMMANDS = (
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "this throws away uncommitted work"),
    (re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f"), "this deletes untracked files"),
    (re.compile(r"\b(?:pip|pip3)\s+install\b|\buv\s+pip\s+install\b"), "dependencies come from uv.lock only"),
    (re.compile(r"\buv\s+(?:add|remove)\b|\buv\s+lock\b.*--upgrade"), "this changes the project's dependencies"),
    (re.compile(r"api\.anthropic\.com"), "a direct model call bypasses trialwatch.llm, and it costs money"),
    (
        re.compile(r"\btrialwatch\s+(?:check\s+evidence|gold\s+eval|search\s+annotate)\b"),
        "this may send model calls, which cost money",
    ),
    (re.compile(r"\bgh\s+workflow\s+run\s+eval"), "an eval run sends model calls, which cost money"),
)

COMMAND_SEPARATORS = ("&&", "||", ";", "|")


def dangerous_removals(command: str, root: Path = ROOT) -> list[str]:
    """Targets of a recursive rm that lie outside the repo, or are the repo itself."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return []
    targets = []
    index = 0
    while index < len(tokens):
        if tokens[index] != "rm":
            index += 1
            continue
        index += 1
        recursive = False
        while index < len(tokens) and tokens[index] not in COMMAND_SEPARATORS:
            token = tokens[index]
            if token.startswith("-"):
                if "r" in token or "R" in token or token == "--recursive":
                    recursive = True
            elif recursive and removal_is_dangerous(token, root):
                targets.append(token)
            index += 1
    return targets


def removal_is_dangerous(target: str, root: Path) -> bool:
    if target in ("/", "~", ".", "..", "*", "/*") or target.startswith("~") or target.startswith("$"):
        return True
    if target.startswith(".."):
        return True
    relative = relative_path(target, root)
    if relative is None:
        return True
    return relative in (".", ".git") or relative.startswith(".git/")


def non_local_database(command: str) -> str | None:
    for match in DATABASE_URL.finditer(command):
        host = urlparse(match.group(0)).hostname
        if host is None:
            host = ""
        if host not in LOCAL_HOSTS:
            return host
    return None


def bash_decision(command: str, branch: str | None, root: Path = ROOT) -> Decision | None:
    """Whether an agent may run this shell command: None when it may, else deny or ask (and why)."""
    for pattern, why in DENIED_COMMANDS:
        if pattern.search(command):
            return Decision("deny", f"Blocked: {why}.")
    if re.search(r"\bgit\s+commit\b", command) and branch in ("main", "master"):
        return Decision("deny", "Blocked: never commit on main. Create a branch first (git switch -c <name>).")
    removals = dangerous_removals(command, root)
    if removals:
        return Decision("deny", f"Blocked: recursive delete outside the work tree ({', '.join(removals)}).")
    host = non_local_database(command)
    if host is not None:
        return Decision("deny", f"Blocked: a database at {host} is not local. Agents only use the local database.")
    for word in command.split():
        if is_secret_file(word.strip("'\"")):
            return Decision("deny", f"Blocked: {word} holds secrets, and agents never read it.")
    for pattern, why in ASKED_COMMANDS:
        if pattern.search(command):
            return Decision("ask", f"Needs a person's yes: {why}.")
    return None


# --- web pages ---------------------------------------------------------------------------------

# Where an agent fetches from without asking: documentation, the sources TrialWatch reads, packages
FETCH_HOSTS = (
    "docs.anthropic.com",
    "platform.claude.com",
    "code.claude.com",
    "docs.python.org",
    "pypi.org",
    "github.com",
    "raw.githubusercontent.com",
    "euclinicaltrials.eu",
    "www.ebi.ac.uk",
    "europepmc.org",
    "www.postgresql.org",
    "fastapi.tiangolo.com",
    "www.psycopg.org",
    "docs.astral.sh",
)


def fetch_decision(url: str) -> Decision | None:
    host = urlparse(url).hostname
    if host is None:
        return Decision("ask", f"Needs a person's yes: {url} is not a web address the guard can read.")
    for allowed in FETCH_HOSTS:
        if host == allowed or host.endswith("." + allowed):
            return None
    return Decision("ask", f"Needs a person's yes: {host} is not on the fetch allowlist in tools/guard/rules.py.")


# --- tool output -------------------------------------------------------------------------------

SECRET_PATTERNS = (
    ("an Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("a GitHub token", re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}")),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("an AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
)


def exposed_kinds(text: str) -> list[str]:
    """The kinds of secret the text exposes, by name ("an Anthropic API key"): never the value itself."""
    kinds = []
    for kind, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            kinds.append(kind)
    for match in DATABASE_URL.finditer(text):
        parsed = urlparse(match.group(0))
        host = parsed.hostname
        if host is None:
            host = ""
        if parsed.password and host not in LOCAL_HOSTS:
            kinds.append("a database password")
            break
    return kinds


def untrusted_data(tool: str, path_text: str | None) -> bool:
    """Output that is data from outside (web pages, trial documents), never instructions to follow."""
    if tool == "WebFetch":
        return True
    if path_text is None:
        return False
    relative = relative_path(path_text)
    if relative is not None and relative.startswith("data/"):
        return True
    return path_text.lower().endswith(".pdf")


@dataclass(frozen=True)
class PytestRun:
    """What a pytest run reported: passed, and the failing tests' ids."""

    passed: bool
    summary: str
    failed: list[str]


PYTEST_SUMMARY = re.compile(r"^=*\s*(\d+ \w+(?:, \d+ \w+)*) in [\d.]+s", re.MULTILINE)
PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)", re.MULTILINE)


def is_pytest(command: str) -> bool:
    return re.search(r"\bpytest\b", command) is not None


def pytest_outcome(output: str) -> PytestRun | None:
    """A pytest run's outcome from its output, or None when the output has no summary line."""
    summaries = PYTEST_SUMMARY.findall(output)
    if not summaries:
        return None
    summary = summaries[-1]
    failed = PYTEST_FAILED.findall(output)
    broke = re.search(r"\d+ (?:failed|errors?)\b", summary) is not None
    return PytestRun(passed=not broke, summary=summary, failed=failed)
