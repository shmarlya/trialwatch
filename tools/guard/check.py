"""The guard's file rules from the command line, for pre-commit and CI (the hooks run them too).

    python3 tools/guard/check.py FILE...               the files named (pre-commit passes the staged ones)
    python3 tools/guard/check.py --all                 every file git tracks
    python3 tools/guard/check.py --all --base REF      new skip and xfail markers counted against REF (default HEAD)

Exits 1 and prints one line per finding when a rule is broken.
"""

# Hooks run with whatever python3 the machine has (macOS ships 3.9): keep annotations unevaluated
from __future__ import annotations

import argparse
import subprocess
import sys

import rules


def tracked_files() -> list[str]:
    listed = subprocess.run(["git", "ls-files"], cwd=rules.ROOT, capture_output=True, text=True, check=True)
    return listed.stdout.splitlines()


def main() -> int:
    parser = argparse.ArgumentParser(description="TrialWatch's guard rules on files")
    parser.add_argument("files", nargs="*")
    parser.add_argument("--all", action="store_true", help="check every tracked file")
    parser.add_argument("--base", default="HEAD", help="the revision new skip markers are counted against")
    arguments = parser.parse_args()
    files = arguments.files
    if arguments.all:
        files = tracked_files()
    findings = []
    for file in files:
        relative = rules.relative_path(file)
        if relative is None or not relative.endswith(".py"):
            continue
        path = rules.ROOT / relative
        if not path.exists():
            continue
        before = rules.git_text(arguments.base, relative)
        for finding in rules.file_findings(relative, path.read_text(), before):
            findings.append(finding)
    for finding in findings:
        print(f"[{finding.rule}] {finding.message}")
    if findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
