"""The fixtures drawn from real projects, read from fixtures/<name>/.

The format is described in "Real-world fixtures" in evals/METHODOLOGY.md.
"""
import json
import re
from dataclasses import MISSING, dataclass, fields
from pathlib import Path

from evals.real_world.tracebacks import (
    HEADER,
    ends_with_exception,
    has_frame_line,
    names_file,
    parse_traceback,
    replace_home_users,
    strip_log_prefixes,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

LICENSES = ("MIT", "BSD-2-Clause", "BSD-3-Clause", "Apache-2.0")

# Directories left out of the index, at any depth: those the package leaves out by
# default, tests and translations.
DEFAULT_EXCLUDE_DIRS = (
    "migrations", "venv", ".venv", "env", "node_modules", "static", "media", ".git",
    "test", "tests", "locale",
)


class FixtureError(ValueError):
    """A stored fixture is not valid. The message names the fixture and field."""


@dataclass(frozen=True)
class RealWorldFixture:
    name: str
    repo_url: str
    license: str  # SPDX id
    issue_url: str
    fix_url: str  # the merged pull request
    pre_fix_sha: str
    fix_sha: str
    expected_exception: str
    exception_message: str  # the text after the exception class, "" if there is none
    expected_cause: str
    # "path:function", or "path" for a template or settings file. One or two.
    expected_fix_locations: tuple
    # Whether the traceback names the file of any expected fix location.
    fix_in_traceback: bool
    # Both relative to the root of the checkout. index_exclude holds files or
    # globs; "*" also matches "/".
    source_paths: tuple
    index_exclude: tuple
    # Added lines of the fix, stripped, that a reviewer accepted as ordinary code
    # that is already elsewhere in the source. The audit does not fail on them.
    realistic_lines: tuple
    # From traceback.txt and fix.diff, not fixture.json.
    traceback: str
    fix_diff: str
    # Optional in fixture.json. Replaces the default.
    index_exclude_dirs: tuple = DEFAULT_EXCLUDE_DIRS


_FILES = {"traceback": "traceback.txt", "fix_diff": "fix.diff"}
_JSON_FIELDS = {field.name: field.type for field in fields(RealWorldFixture)
                if field.name not in _FILES}
_OPTIONAL_FIELDS = {field.name for field in fields(RealWorldFixture)
                    if field.default is not MISSING}


def load_fixtures(fixtures_dir=FIXTURES_DIR):
    """Every fixture under `fixtures_dir`, by name. Raises FixtureError if any
    of them is not valid.
    """
    return [load_fixture(path) for path in sorted(Path(fixtures_dir).iterdir()) if path.is_dir()]


def load_fixture(directory):
    """The fixture in `directory`. Raises FixtureError if it is not valid."""
    directory = Path(directory)
    values = _read_json(directory)
    for field, filename in _FILES.items():
        values[field] = _read_text(directory, filename)
    fixture = RealWorldFixture(**values)
    problems = list(_problems(fixture, directory.name))
    if problems:
        raise _error(directory, *problems)
    return fixture


def _error(directory, *problems):
    """A FixtureError for one or more (field, problem) pairs."""
    return FixtureError(
        "\n".join(f"{directory.name}: {field}: {problem}" for field, problem in problems)
    )


def _read_text(directory, filename):
    try:
        # Bytes, because the line endings in a diff have to match the source's.
        return (directory / filename).read_bytes().decode("utf-8")
    except FileNotFoundError:
        raise _error(directory, (filename, "missing")) from None
    except UnicodeDecodeError as exc:
        raise _error(directory, (filename, exc)) from None


def _read_json(directory):
    """fixture.json as keyword arguments, with every required field there and
    each of the right type.
    """
    try:
        values = json.loads(_read_text(directory, "fixture.json"))
    except json.JSONDecodeError as exc:
        raise _error(directory, ("fixture.json", exc)) from None
    if not isinstance(values, dict):
        raise _error(directory, ("fixture.json", "not an object"))
    missing = _JSON_FIELDS.keys() - _OPTIONAL_FIELDS - values.keys()
    unknown = values.keys() - _JSON_FIELDS.keys()
    if missing or unknown:
        problem = f"missing or unknown fields: {', '.join(sorted(missing | unknown))}"
        raise _error(directory, ("fixture.json", problem))
    for field, value in values.items():
        kind = _JSON_FIELDS[field]
        if kind is tuple:
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise _error(directory, (field, "not a list of strings"))
            values[field] = tuple(value)
        elif not isinstance(value, kind):
            raise _error(directory, (field, f"not a {kind.__name__}"))
        elif value == "" and field != "exception_message":
            raise _error(directory, (field, "empty"))
    return values


def _problems(fixture, directory_name):
    """Yield (field, problem) for each rule `fixture` breaks."""
    if fixture.name != directory_name:
        yield "name", f"{fixture.name!r} is not the name of its directory"
    if fixture.license not in LICENSES:
        yield "license", f"{fixture.license!r} is not one of {', '.join(LICENSES)}"
    if not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+(?<!\.git)", fixture.repo_url):
        yield "repo_url", f"{fixture.repo_url!r} is not https://github.com/OWNER/REPO"
    # The audit takes the numbers it searches for from these two.
    for field, kind in (("issue_url", "issues"), ("fix_url", "pull")):
        url = getattr(fixture, field)
        if not re.fullmatch(rf"{re.escape(fixture.repo_url)}/{kind}/[0-9]+", url):
            yield field, f"{url!r} is not {fixture.repo_url}/{kind}/NUMBER"
    for field in ("pre_fix_sha", "fix_sha"):
        sha = getattr(fixture, field)
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            yield field, f"{sha!r} is not 40 lowercase hex characters"

    if len(fixture.expected_fix_locations) not in (1, 2):
        yield "expected_fix_locations", "needs one or two entries"
    if not fixture.source_paths:
        yield "source_paths", "needs at least one entry"
    fix_paths = [location.partition(":")[0] for location in fixture.expected_fix_locations]
    for field, paths in (
        ("expected_fix_locations", fix_paths),
        ("source_paths", fixture.source_paths),
        ("index_exclude", fixture.index_exclude),
    ):
        for path in paths:
            if not _stays_inside(path):
                yield field, f"{path!r} is not a path inside the checkout"
    for name in fixture.index_exclude_dirs:
        if not re.fullmatch(r"[^\\/]+", name):
            yield "index_exclude_dirs", f"{name!r} is not the name of a directory"

    added, _ = diff_lines(fixture.fix_diff)
    for line in fixture.realistic_lines:
        if line not in added:
            yield "realistic_lines", f"{line!r} is not a line that fix.diff adds, stripped"

    if HEADER not in fixture.traceback:
        yield "traceback.txt", f"no {HEADER!r}"
    if replace_home_users(fixture.traceback) != fixture.traceback:
        yield "traceback.txt", "has a home directory with a user name in it"
    if strip_log_prefixes(fixture.traceback) != fixture.traceback:
        yield "traceback.txt", "has log prefixes on its lines"
    try:
        ending = parse_traceback(fixture.traceback).ending
    except ValueError as exc:
        yield "traceback.txt", f"has {exc}"
    else:
        if has_frame_line(ending):
            yield "traceback.txt", (
                "has frames after the exception. Its code lines may have lost their "
                "indentation, which scrub_traceback() restores"
            )
        name, message = fixture.expected_exception, fixture.exception_message
        if not ends_with_exception(ending, name, message):
            yield "exception_message", f"the traceback does not end with {name} and {message!r}"
    named = any(names_file(fixture.traceback, path) for path in fix_paths)
    if fixture.fix_in_traceback != named:
        yield "fix_in_traceback", (
            f"is {fixture.fix_in_traceback}, but the traceback "
            f"{'names' if named else 'does not name'} a file in expected_fix_locations"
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


def _stays_inside(path):
    """Whether `path` is relative, on Windows too, and has no ".." in it."""
    parts = re.split(r"[\\/]", path)
    return parts[0] != "" and ":" not in parts[0] and ".." not in parts
