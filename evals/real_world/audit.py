#!/usr/bin/env python
"""Does the source a real-world fixture is replayed against give away its fix?

    python evals/real_world/audit.py NAME

fetches the fixture's source and prints what it finds. It exits non-zero on
anything but a HINT. What to do about a finding is in "Real-world fixtures" in
evals/METHODOLOGY.md. The source is read, never run.
"""
import argparse
import ast
import os
import re
import sys
from collections import namedtuple
from fnmatch import fnmatchcase
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.real_world.fetch import CHECKOUTS_DIR, FetchError, fetch_source, run_git  # noqa: E402
from evals.real_world.loader import FIXTURES_DIR, FixtureError, load_fixture  # noqa: E402

# An added line shorter than this is not searched for. In Django's own source,
# more than half of the lines below this length occur more than once ("else:",
# "return None"), so finding one says nothing about the fix. Of the longer
# lines, most occur once. Erring on the short side is deliberate: a false
# finding costs an index_exclude entry, a missed leak costs the result.
MIN_LEAK_LENGTH = 20

# kind is LEAK (the source states the fix), HINT (it points at the issue or the
# fix) or INVALID (the fixture does not match its source).
Finding = namedtuple("Finding", ["kind", "where", "message"])


def audit(fixture, checkout):
    """The Findings for `fixture`, given the checkout of its source."""
    return [
        *_check_diff(fixture, checkout),
        *_check_fix_locations(fixture, checkout),
        *_check_source_paths(fixture, checkout),
        *_scan(fixture, checkout),
    ]


def source_files(fixture, checkout):
    """The files to index: those under source_paths, minus index_exclude. Paths
    are relative to `checkout`, with forward slashes.
    """
    files = set()
    for source_path in fixture.source_paths:
        for root, directories, names in os.walk(checkout / source_path):
            if ".git" in directories:
                directories.remove(".git")
            files.update((Path(root) / name).relative_to(checkout).as_posix() for name in names)
    return sorted(
        path for path in files
        if not any(fnmatchcase(path, pattern) for pattern in fixture.index_exclude)
    )


def diff_lines(diff):
    """The lines `diff` adds and the lines it removes, as two sets, stripped."""
    added, removed = set(), set()
    old_left = new_left = 0  # lines left in the current hunk
    for line in diff.split("\n"):
        if old_left <= 0 and new_left <= 0:
            # Between hunks, where "+++ b/path" is not an added line.
            hunk = re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
            if hunk:
                old_left, new_left = (int(count or 1) for count in hunk.groups())
        elif line.startswith("+"):
            added.add(line[1:].strip())
            new_left -= 1
        elif line.startswith("-"):
            removed.add(line[1:].strip())
            old_left -= 1
        elif not line.startswith("\\"):  # "\ No newline at end of file"
            old_left -= 1
            new_left -= 1
    return added, removed


def _check_diff(fixture, checkout):
    result = run_git(checkout, "apply", "--check", "-", stdin=fixture.fix_diff.encode("utf-8"))
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        yield Finding("INVALID", "fix.diff", f"does not apply: {message}")


def _check_fix_locations(fixture, checkout):
    for location in fixture.expected_fix_locations:
        path, _, name = location.partition(":")
        if not (checkout / path).is_file():
            yield Finding("INVALID", "expected_fix_locations", f"no file {path}")
        elif name and not _defines(checkout / path, name):
            yield Finding("INVALID", "expected_fix_locations", f"no {name} in {path}")


def _check_source_paths(fixture, checkout):
    for path in fixture.source_paths:
        if not (checkout / path).is_dir():
            yield Finding("INVALID", "source_paths", f"no directory {path}")


def _defines(path, name):
    """Whether the Python file at `path` defines a function or class `name`,
    at any depth. A method may be given as "method" or "Class.method".
    """
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return False
    return any(f".{defined}".endswith(f".{name}") for defined in _definitions(tree))


def _definitions(node, prefix=""):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield prefix + child.name
            yield from _definitions(child, f"{prefix}{child.name}.")
        else:
            yield from _definitions(child, prefix)


def _scan(fixture, checkout):
    """Yield a Finding for each line of the indexed source that gives away the
    fix or refers to it.
    """
    added, removed = diff_lines(fixture.fix_diff)
    leaks = sorted(
        line for line in added if len(line) >= MIN_LEAK_LENGTH and re.search(r"\w", line)
    )
    reference = _reference_pattern(fixture)
    for path in source_files(fixture, checkout):
        text = (checkout / path).read_text(encoding="utf-8", errors="ignore")
        for number, line in enumerate(text.split("\n"), 1):
            where = f"{path}:{number}"
            # A line the diff removes is the bug, or code the fix only moves or
            # indents.
            if line.strip() not in removed:
                for leak in leaks:
                    if leak in line:
                        yield Finding("LEAK", where, f"has a line the fix adds: {leak[:200]}")
            if _has_hash(line, fixture.fix_sha):
                yield Finding("LEAK", where, f"has the fix commit's hash: {line.strip()[:200]}")
            if reference.search(line):
                yield Finding("HINT", where, f"refers to the issue or fix: {line.strip()[:200]}")


def _reference_pattern(fixture):
    """Matches "#123", "GH-123", "issue 123" and ".../pull/123", for the number
    of the issue or the fix.
    """
    numbers = "|".join(url.rpartition("/")[2] for url in (fixture.issue_url, fixture.fix_url))
    return re.compile(
        r"(?:#|(?<![a-z])(?:gh|issues?|pull|pr|bug|ticket)[\s_:#/-]*)"
        rf"(?:{numbers})(?![a-z0-9])",
        re.IGNORECASE,
    )


def _has_hash(line, sha):
    """Whether `line` has `sha`, or at least its first seven digits, which is
    git's own shortest abbreviation.
    """
    return any(sha.startswith(digits) for digits in re.findall(r"\b[0-9a-f]{7,40}\b", line))


def main(argv=None, fixtures_dir=FIXTURES_DIR, checkouts_dir=CHECKOUTS_DIR):
    parser = argparse.ArgumentParser(description="Audit the source of one real-world fixture.")
    parser.add_argument("name", metavar="NAME", help="a directory in evals/real_world/fixtures/")
    args = parser.parse_args(argv)
    try:
        fixture = load_fixture(fixtures_dir / args.name)
        checkout = fetch_source(fixture.repo_url, fixture.pre_fix_sha, checkouts_dir)
    except (FixtureError, FetchError) as exc:
        sys.exit(str(exc))

    findings = audit(fixture, checkout)
    for finding in findings:
        print(f"{finding.kind} {finding.where}: {finding.message}")
    print(f"{args.name}: {len(findings)} finding(s) in {len(source_files(fixture, checkout))} files")
    return int(any(finding.kind != "HINT" for finding in findings))


if __name__ == "__main__":
    sys.exit(main())
