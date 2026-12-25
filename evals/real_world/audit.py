#!/usr/bin/env python
"""Does the source a real-world fixture is replayed against give away its fix?

    python evals/real_world/audit.py NAME

fetches the fixture's source and prints what it finds, then how the traceback
fits that source. It exits non-zero on a LEAK or INVALID finding. What to do
about a finding is in "Real-world fixtures" in evals/METHODOLOGY.md. The source
is read, never run.
"""
import argparse
import ast
import re
import sys
from collections import namedtuple
from fnmatch import fnmatchcase
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.real_world.fetch import CHECKOUTS_DIR, FetchError, fetch_source, run_git  # noqa: E402
from evals.real_world.frames import (  # noqa: E402
    check_lines,
    describe_frames,
    innermost_check,
    map_frames,
    project_files,
)
from evals.real_world.loader import (  # noqa: E402
    FIXTURES_DIR,
    FixtureError,
    diff_lines,
    load_fixture,
)

# An added line shorter than this is not searched for. In Django's own source,
# more than half of the lines below this length occur more than once ("else:",
# "return None"), so finding one says nothing about the fix. Of the longer
# lines, most occur once. Erring on the short side is deliberate: a false
# finding costs an index_exclude entry, a missed leak costs the result.
MIN_LEAK_LENGTH = 20

# kind is LEAK (the source states the fix), REALISTIC (it has a line of the fix
# that was accepted), HINT (it points at the issue or the fix) or INVALID (the
# fixture does not match its source). Only LEAK and INVALID fail the audit.
Finding = namedtuple("Finding", ["kind", "where", "message"])

# How many places are printed for one finding that has more than this many.
PLACES_SHOWN = 3


def audit(fixture, checkout):
    """The Findings for `fixture`, given the checkout of its source."""
    return [
        *_check_diff(fixture, checkout),
        *_check_fix_locations(fixture, checkout),
        *_check_source_paths(fixture, checkout),
        *_check_innermost_frame(fixture, checkout),
        *_scan(fixture, checkout),
    ]


def source_files(fixture, checkout):
    """The files to index: the project_files(), minus index_exclude_dirs and
    index_exclude.
    """
    return [
        path for path in project_files(fixture, checkout)
        if not set(fixture.index_exclude_dirs).intersection(path.split("/")[:-1])
        and not any(fnmatchcase(path, pattern) for pattern in fixture.index_exclude)
    ]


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
        elif name and not definitions_named(checkout / path, name):
            yield Finding("INVALID", "expected_fix_locations", f"no {name} in {path}")


def _check_source_paths(fixture, checkout):
    for path in fixture.source_paths:
        if not (checkout / path).is_dir():
            yield Finding("INVALID", "source_paths", f"no directory {path}")


def _check_innermost_frame(fixture, checkout):
    mapped = map_frames(fixture, checkout)
    check = innermost_check(mapped, check_lines(mapped, checkout))
    if check and check.recorded != check.source:
        yield Finding(
            "INVALID",
            f"{check.path}:{check.line}",
            "retrieval would search with the wrong code: the traceback's innermost project "
            f"frame has {check.recorded!r}, the source {check.source!r}",
        )


def definitions_named(path, name):
    """The syntax tree nodes of the functions and classes called `name` in the
    Python file at `path`, at any depth. A method may be given as "method" or
    "Class.method". If one has exactly this name, "method" at the top level for
    example, those in a class are not meant.
    """
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return []
    definitions = list(_definitions(tree))
    return [node for defined, node in definitions if defined == name] or [
        node for defined, node in definitions if defined.endswith(f".{name}")
    ]


def _definitions(node, prefix=""):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield prefix + child.name, child
            yield from _definitions(child, f"{prefix}{child.name}.")
        else:
            yield from _definitions(child, prefix)


def _scan(fixture, checkout):
    """Yield a Finding for each line of the indexed source that gives away the
    fix or refers to it, and for each realistic line that no source line has.
    """
    find_fix_lines = fix_line_finder(fixture)
    reference = _reference_pattern(fixture)
    unmatched = set(fixture.realistic_lines)
    for path in source_files(fixture, checkout):
        text = (checkout / path).read_text(encoding="utf-8", errors="ignore")
        for number, line in enumerate(text.split("\n"), 1):
            where = f"{path}:{number}"
            matched = find_fix_lines(line)
            unmatched.difference_update(matched)
            yield from _leak_findings(fixture, where, line, matched)
            if reference.search(line):
                yield Finding("HINT", where, f"refers to the issue or fix: {line.strip()[:200]}")
    for line in sorted(unmatched):
        message = f"no source line would be a LEAK for it: {line[:200]}"
        yield Finding("INVALID", "realistic_lines", message)


def fix_line_finder(fixture):
    """A function that takes a line of source and returns the lines of the fix
    that it contains, realistic ones too.
    """
    added, removed = diff_lines(fixture.fix_diff)
    leaks = sorted(
        line for line in added if len(line) >= MIN_LEAK_LENGTH and re.search(r"\w", line)
    )

    def find_fix_lines(line):
        # A line the diff removes is the bug, or code the fix only moves or
        # indents.
        return [] if line.strip() in removed else [leak for leak in leaks if leak in line]

    return find_fix_lines


def _leak_findings(fixture, where, line, matched):
    """Yield the LEAK and REALISTIC findings for one source line, which contains
    the `matched` lines of the fix.
    """
    has_hash = _has_hash(line, fixture.fix_sha)
    # REALISTIC only if nothing else makes this source line a LEAK.
    is_leak = has_hash or not set(fixture.realistic_lines).issuperset(matched)
    for leak in matched:
        message = f"has a line the fix adds: {leak}"
        if leak not in fixture.realistic_lines:
            yield Finding("LEAK", where, message)
        elif not is_leak:
            yield Finding("REALISTIC", where, message)
    if has_hash:
        yield Finding("LEAK", where, f"has the fix commit's hash: {line.strip()[:200]}")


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


def fails(findings):
    """Whether any of `findings` rules the fixture out."""
    return any(finding.kind in ("LEAK", "INVALID") for finding in findings)


def report(findings, verbose=False):
    """Yield the lines to print. Findings that differ only in where they are,
    if there are more than PLACES_SHOWN, are printed once with their places.
    """
    grouped = {}
    for finding in findings:
        grouped.setdefault((finding.kind, finding.message), []).append(finding.where)
    for (kind, message), places in grouped.items():
        if len(places) <= PLACES_SHOWN:
            yield from (f"{kind} {where}: {message}" for where in places)
            continue
        yield f"{kind} {len(places)} places: {message}"
        shown = places if verbose else places[:PLACES_SHOWN]
        yield from (f"  {where}" for where in shown)
        if len(places) > len(shown):
            yield f"  and {len(places) - len(shown)} more (--verbose lists them)"


def main(argv=None, fixtures_dir=FIXTURES_DIR, checkouts_dir=CHECKOUTS_DIR):
    parser = argparse.ArgumentParser(description="Audit the source of one real-world fixture.")
    parser.add_argument("name", metavar="NAME", help="a directory in evals/real_world/fixtures/")
    parser.add_argument("--verbose", action="store_true", help="list every place of every finding")
    args = parser.parse_args(argv)
    try:
        fixture = load_fixture(fixtures_dir / args.name)
        checkout = fetch_source(fixture.repo_url, fixture.pre_fix_sha, checkouts_dir)
    except (FixtureError, FetchError) as exc:
        sys.exit(str(exc))

    # A scrubbed traceback can still end in a log line, so show the reviewer.
    ending = [line for line in fixture.traceback.splitlines() if line.strip()][-1]
    print(f"traceback.txt ends with: {ending}")
    findings = audit(fixture, checkout)
    for line in report(findings, args.verbose):
        print(line)
    print(f"{args.name}: {len(findings)} finding(s) in {len(source_files(fixture, checkout))} files")
    mapped = map_frames(fixture, checkout)
    for line in describe_frames(mapped, check_lines(mapped, checkout)):
        print(line)
    return int(fails(findings))


if __name__ == "__main__":
    sys.exit(main())
