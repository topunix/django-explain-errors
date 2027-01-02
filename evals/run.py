#!/usr/bin/env python
"""Eval harness entry point. See evals/README.md for how to run this and how
to read its output.

Not part of the test suite. This costs money, hits real APIs, and gives
slightly different answers every run -- the maintainer runs it by hand when
a change might affect explanation quality. `tests/test_eval_*.py` cover the
plumbing here with everything mocked; they do not run this script for real.
"""
import argparse
import ast
import datetime
import hashlib
import json
import logging
import os
import random
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
FIXTURE_APP_DIR = EVALS_DIR / "fixture_app"
BLOG_DIR = FIXTURE_APP_DIR / "blog"
RESULTS_DIR = EVALS_DIR / "results"
DB_PATH = FIXTURE_APP_DIR / "eval_fixture_app.sqlite3"
INDEX_PATH = FIXTURE_APP_DIR / ".eval_rag_index.db"


# One judge source segment: its label, its text, and where that text lives.
# `spans` is a tuple of (absolute_path, start_line, end_line), 1-based inclusive.
JudgeSegment = namedtuple("JudgeSegment", ["label", "content", "spans"])


def _function_source_and_lines(file_text, function_name, lineno):
    """Return (source, line_ranges) for the function or method named
    `function_name` whose body contains `lineno`, or None if there is no
    such function. `source` is its exact source text; `line_ranges` holds
    one 1-based inclusive (start, end) per piece of `source`: the matched
    function, then each appended same-class method.

    Matching by name alone picks whichever same-named definition appears
    first in the file -- wrong whenever more than one class defines a
    method of that name (every model's own `__str__`, for instance).
    `lineno` (the frame's line, or the view's `co_firstlineno` when there
    is no frame) disambiguates by pointing at the actual definition that
    ran.

    If the matched method is itself a class method, also appends the
    source of any other method on the same class that its body reaches
    via `self.<name>` -- one level, not followed recursively. Without
    this, a two-method cycle like `Comment.__str__` returning
    `self.summary` while `Comment.summary` calls back into `str(self)`
    shows the judge only half the loop it is asked to verify claims
    about.
    """
    tree = ast.parse(file_text)

    target = None
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
            and node.lineno <= lineno <= (node.end_lineno or node.lineno)
        ):
            target = node
            break
    if target is None:
        return None

    source = ast.get_source_segment(file_text, target)
    line_ranges = [(target.lineno, target.end_lineno)]

    enclosing_class = next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and target in node.body
        ),
        None,
    )
    if enclosing_class is not None:
        self_referenced = {
            child.attr
            for child in ast.walk(target)
            if isinstance(child, ast.Attribute)
            and isinstance(child.value, ast.Name)
            and child.value.id == "self"
        }
        for method in enclosing_class.body:
            if (
                isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
                and method is not target
                and method.name in self_referenced
            ):
                source += "\n\n" + ast.get_source_segment(file_text, method)
                line_ranges.append((method.lineno, method.end_lineno))

    return source, line_ranges


def _url_pattern_and_lines(urls_text, view_name):
    """Return (source, (start, end)) for the path()/re_path() call in
    `urls_text` that routes to `view_name` (matched as `views.view_name`,
    however the view module was imported), or None if it isn't there.
    `source` is the call's exact source text; (start, end) is its 1-based
    inclusive line range.
    """
    tree = ast.parse(urls_text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for arg in node.args:
                if isinstance(arg, ast.Attribute) and arg.attr == view_name:
                    return (
                        ast.get_source_segment(urls_text, node),
                        (node.lineno, node.end_lineno),
                    )
    return None


def _extract_setting(settings_text, name):
    result = _setting_and_lines(settings_text, name)
    return None if result is None else result[0]


def _setting_and_lines(settings_text, name):
    """Return (source, (start, end)) for the module-level assignment (plain
    or annotated) to `name` in `settings_text`, or None if there isn't one.
    `source` is the assignment's exact source text; (start, end) is its
    1-based inclusive line range.
    Only top-level statements count: an assignment of the same name nested
    in a function or class is ignored.
    """
    tree = ast.parse(settings_text)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            return (
                ast.get_source_segment(settings_text, node),
                (node.lineno, node.end_lineno),
            )
    return None


def _settings_source(fixture):
    segment = _settings_segment(fixture)
    return None if segment is None else (segment.label, segment.content)


def _settings_segment(fixture):
    """The JudgeSegment (label, content, spans) for the one setting a fixture's
    `expected_fix_location` names, or None when that location is not a
    `settings.py` file. Raises RuntimeError rather than ever falling back
    to the whole file.
    """
    location = fixture.expected_fix_location
    path, sep, name = location.rpartition(":")
    if not sep:
        path, name = location, ""
    if Path(path).name != "settings.py":
        return None
    if not name:
        raise RuntimeError(
            f"fixture {fixture.name!r}: expected_fix_location {location!r} is a "
            "settings file but names no setting (expected '<path>:<name>')"
        )
    settings_path = EVALS_DIR / path
    if not settings_path.is_file():
        raise RuntimeError(
            f"fixture {fixture.name!r}: settings file {settings_path} does not "
            "exist -- the judge source extractor is out of sync with the fixture app"
        )
    found = _setting_and_lines(settings_path.read_text(), name)
    if found is None:
        raise RuntimeError(
            f"fixture {fixture.name!r}: could not find setting {name!r} in "
            f"{settings_path} -- the judge source extractor is out of sync "
            "with the fixture app"
        )
    content, (start, end) = found
    return JudgeSegment(
        f"{path} ({name})", content, ((str(settings_path), start, end),)
    )


def _build_judge_source(fixture, exception):
    """(label, content) pairs for the judge: `_judge_segments` without the
    spans."""
    return [(s.label, s.content) for s in _judge_segments(fixture, exception)]


def _judge_segments(fixture, exception):
    """JudgeSegments (label, content, spans) behind evals.judge.format_source_section: the
    failing function's own source (plus, for a method, one level of any
    other same-class method it reaches via `self.<name>` --
    see `_function_source_and_lines`), the urls.py pattern that routes to
    this fixture's view, any templates the fixture names via its
    `templates` field, and, when `expected_fix_location` is a settings.py
    file, that one named setting (extracted alone, never the whole file; see
    `_extract_setting`). Deliberately not whole modules -- 300 lines of
    unrelated views is exactly the kind of noise that makes the judge
    assume "unverified" rather than check.

    `exception` is the real exception instance the fixture raised (with its
    original __traceback__), or None if it wasn't captured. Its innermost
    *project* frame (via explain_errors.rag.retriever.extract_project_frames,
    reused rather than re-implemented here) names the failing function most
    of the time. It can be empty, though: a call with a bad keyword argument
    raises TypeError attributed to the caller's frame before the callee's own
    frame exists at all, so a project frame is never created for it
    (unexpected_kwarg is exactly this case). When that happens, fall back to
    the view this fixture's URL routes to -- the same function the traceback
    and known facts are about either way.
    """
    from django.urls import resolve

    from explain_errors.rag.retriever import extract_project_frames

    match = resolve(urlsplit(fixture.url).path)
    view_name = match.func.__name__

    frame = None
    if exception is not None:
        project_frames = extract_project_frames(exception)
        if project_frames:
            frame = project_frames[-1]

    if frame is not None:
        function_file = Path(frame.filename)
        function_name = frame.name
        function_lineno = frame.lineno
    else:
        function_file = Path(match.func.__code__.co_filename)
        function_name = view_name
        function_lineno = match.func.__code__.co_firstlineno

    function_found = _function_source_and_lines(
        function_file.read_text(), function_name, function_lineno
    )
    if function_found is None:
        raise RuntimeError(
            f"fixture {fixture.name!r}: could not find function {function_name!r} "
            f"in {function_file} -- the judge source extractor is out of sync "
            "with the fixture app"
        )
    function_source, function_ranges = function_found
    sources = [
        JudgeSegment(
            f"blog/{function_file.name} ({function_name})",
            function_source,
            tuple((str(function_file), start, end) for start, end in function_ranges),
        )
    ]

    urls_text = (BLOG_DIR / "urls.py").read_text()
    url_found = _url_pattern_and_lines(urls_text, view_name)
    if url_found is None:
        raise RuntimeError(
            f"fixture {fixture.name!r}: could not find a urls.py pattern "
            f"routing to {view_name!r}"
        )
    url_pattern, (url_start, url_end) = url_found
    sources.append(
        JudgeSegment(
            f"blog/urls.py ({view_name} route)",
            url_pattern,
            ((str(BLOG_DIR / "urls.py"), url_start, url_end),),
        )
    )

    for template_name in fixture.templates:
        template_path = BLOG_DIR / "templates" / template_name
        template_text = template_path.read_text()
        last_line = max(len(template_text.splitlines()), 1)
        sources.append(
            JudgeSegment(
                template_name, template_text, ((str(template_path), 1, last_line),)
            )
        )

    setting_segment = _settings_segment(fixture)
    if setting_segment is not None:
        sources.append(setting_segment)

    return sources


# USD per 1K tokens. Best-effort, current as of this writing -- update when
# it drifts enough to matter, or drop a model's entry to skip its estimate.
PRICING_PER_1K_TOKENS = {
    # Keep the gpt-4o-mini and gpt-4o entries: the pre-migration baseline
    # (Evals #9) was generated with gpt-4o-mini and its cost is still estimated.
    "gpt-4o-mini": {"prompt": 0.00015, "completion": 0.0006},
    "gpt-4o": {"prompt": 0.0025, "completion": 0.01},
    # gpt-6-luna standard rates ($0.10 / $0.50 per 1M tokens), checked
    # 2026-10-16 against https://developers.openai.com/api/docs/models/gpt-6-luna.
    # Ignores the surcharge for prompts over 272K tokens; eval prompts are far
    # below it. A reasoning model: reasoning tokens bill as completion tokens.
    "gpt-6-luna": {"prompt": 0.0001, "completion": 0.0005},
    # OpenRouter slug for the judge model this harness has actually been run
    # against; OpenRouter passes Anthropic's first-party rates through
    # unchanged ($2.00 / $10.00 per 1M tokens). Calibrated against a real
    # bill: the 2026-09-20 run recorded 107,805 judge prompt tokens and
    # 114,120 judge completion tokens for one `--runs 3` pass, and
    # OpenRouter billed $1.36 for that day -- this entry reproduces $1.36
    # from those counts.
    "anthropic/claude-sonnet-5": {"prompt": 0.002, "completion": 0.01},
    # The Anthropic API model ID: the same model and rates as the OpenRouter
    # entry above ($2.00 / $10.00 per 1M tokens), checked 2026-12-29 against
    # https://platform.claude.com/docs/en/models/sonnet-5/overview.
    "claude-sonnet-5": {"prompt": 0.002, "completion": 0.01},
}


def _setup_django():
    """Point Django at the fixture app's settings module and load the app
    registry. The fixture app is a standalone Django project (its own
    manage.py, settings.py, urls.py), not an installed package -- it is put
    on sys.path exactly like manage.py would, plus the repo root so
    `explain_errors` and `evals` import normally.
    """
    for path in (str(REPO_ROOT), str(FIXTURE_APP_DIR)):
        if path not in sys.path:
            sys.path.insert(0, path)
    # Force, not setdefault: the fixture app owns its own settings module
    # unconditionally. A caller's ambient DJANGO_SETTINGS_MODULE (e.g. the
    # test suite's test_settings, if this somehow ran in that process) would
    # otherwise point Django at an app registry that has never heard of
    # `blog` and does not know INSTALLED_APPS needs it.
    os.environ["DJANGO_SETTINGS_MODULE"] = "settings"

    import django

    django.setup()


def _reset_database():
    """Fresh schema and seed data for every run, so fixture URLs that
    assume specific row ids (see evals/fixture_app/seed.py) are reliable.
    """
    from django.core.management import call_command

    if DB_PATH.exists():
        DB_PATH.unlink()
    call_command("migrate", run_syncdb=True, verbosity=0)

    from seed import seed

    seed()


def _build_rag_index():
    from django.test import override_settings

    from explain_errors.rag.indexer import build_index

    if INDEX_PATH.exists():
        INDEX_PATH.unlink()

    with override_settings(
        EXPLAIN_ERRORS_RAG_INCLUDE=[str(FIXTURE_APP_DIR)],
        EXPLAIN_ERRORS_RAG_INDEX_PATH=str(INDEX_PATH),
    ):
        return build_index()


def _git_sha():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


class _UsageCaptureHandler(logging.Handler):
    """Picks the token-usage debug line (middleware.py) out of the
    `explain_errors` logger for the duration of one request.
    """

    PREFIX = "explain_errors: token usage"

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.usage = None

    def emit(self, record):
        if isinstance(record.msg, str) and record.msg.startswith(self.PREFIX):
            prompt_tokens, completion_tokens = record.args
            self.usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            }


class _RetrievalCaptureHandler(logging.Handler):
    """Keeps the `explain_errors_retrieval` payload attached to the retriever's
    DEBUG candidates record (retriever.py). `retrieval` is the payload of the
    last such record, or None if none arrived.
    """

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.retrieval = None

    def emit(self, record):
        payload = getattr(record, "explain_errors_retrieval", None)
        if payload is not None:
            self.retrieval = payload


GENERATION_FAILURE_PREFIX = "Failed to get an explanation from the model API:"
_GENERATION_FAILURE_RE = re.compile(
    "^" + re.escape(GENERATION_FAILURE_PREFIX) + r" ?(.*)$", re.MULTILINE
)


class _TeeStdout:
    """Passes writes through to the real stdout while keeping a copy, so the
    harness can read the middleware's failure line without hiding it.
    """

    def __init__(self, wrapped):
        self._wrapped = wrapped
        self._chunks = []

    def write(self, text):
        self._chunks.append(text)
        return self._wrapped.write(text)

    def flush(self):
        self._wrapped.flush()

    def __getattr__(self, name):
        return getattr(self._wrapped, name)

    def getvalue(self):
        return "".join(self._chunks)


def parse_generation_error(stdout_text):
    """The <reason> from the middleware's "Failed to get an explanation from
    the model API: <reason>" stdout line (first line of it), or None.
    """
    match = _GENERATION_FAILURE_RE.search(stdout_text or "")
    if match is None:
        return None
    return match.group(1).strip() or None


def is_generation_failure(call):
    """True when a call produced no usable explanation. Reads the recorded
    flag; results files from before the flag existed fall back to checking
    the explanation itself.
    """
    flag = call.get("generation_failed")
    if flag is not None:
        return bool(flag)
    explanation = call.get("explanation")
    return not (isinstance(explanation, str) and explanation.strip())


def _capture_call(fn):
    """Run fn() (a single request through the fixture app), returning
    (result, captured) where captured holds the exception type and instance
    the middleware actually handled, the sanitized traceback text sent to
    the generator, token usage if the generator reported any, and the reason
    from the middleware's stdout failure line (`generation_error`) if the
    generation failed.

    Exception type can't be read off got_request_exception: that signal
    only fires when the exception is left to propagate (preserve mode), and
    this harness always runs with EXPLAIN_ERRORS_PRESERVE_DEBUG_PAGE=False
    (section 3) so it can read the explanation out of the JSON 500 body.
    Instead this spies on sanitize_traceback, which middleware.py always
    calls, synchronously, from inside the `except Exception:` block in
    process_exception -- so sys.exc_info() is still live when it runs.

    The captured exception instance (with its original __traceback__) is
    kept only in memory, for _build_judge_source -- it never goes into the
    JSON results file; "traceback" (the sanitized text) does.
    """
    import explain_errors.middleware as mw_mod
    from explain_errors.sanitize import sanitize_traceback as real_sanitize_traceback

    captured = {
        "exc_type": None,
        "exception": None,
        "traceback": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "generation_error": None,
        "retrieval": None,
    }

    def _spy(tb_text):
        exc_type, exc_value, _tb = sys.exc_info()
        captured["exc_type"] = exc_type
        captured["exception"] = exc_value
        sanitized = real_sanitize_traceback(tb_text)
        captured["traceback"] = sanitized
        return sanitized

    logger = logging.getLogger("explain_errors")
    handler = _UsageCaptureHandler()
    retrieval_handler = _RetrievalCaptureHandler()
    previous_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    logger.addHandler(retrieval_handler)
    # Swapping sys.stdout is process-wide, not per-thread: this relies on
    # generation calls running sequentially (run_all does; only the judge
    # phase is concurrent).
    tee = _TeeStdout(sys.stdout)
    try:
        with patch.object(mw_mod, "sanitize_traceback", side_effect=_spy), redirect_stdout(tee):
            result = fn()
    finally:
        logger.removeHandler(handler)
        logger.removeHandler(retrieval_handler)
        logger.setLevel(previous_level)

    captured["generation_error"] = parse_generation_error(tee.getvalue())

    captured["retrieval"] = retrieval_handler.retrieval

    if handler.usage is not None:
        captured["prompt_tokens"] = handler.usage["prompt_tokens"]
        captured["completion_tokens"] = handler.usage["completion_tokens"]

    return result, captured


def _hit_fixture(client, fixture):
    if fixture.method == "POST":
        return client.post(fixture.url, data=fixture.data)
    return client.get(fixture.url)


def run_fixture(client, fixture, rag_enabled, run_index):
    """Run one fixture once and return (call_record, exception). Raises
    AssertionError if the fixture didn't raise what it's supposed to --
    that means the fixture is broken, not that the middleware misbehaved.

    `exception` is the real exception instance captured for this call (see
    _capture_call) -- kept separate from call_record because it isn't JSON
    serializable and never goes into the results file.
    """
    start = time.perf_counter()
    response, captured = _capture_call(lambda: _hit_fixture(client, fixture))
    latency_seconds = time.perf_counter() - start

    exc_type = captured["exc_type"]
    exc_name = exc_type.__name__ if exc_type is not None else None
    exc_qualname = exc_type.__qualname__ if exc_type is not None else None
    if fixture.expected_exception not in (exc_name, exc_qualname):
        raise AssertionError(
            f"fixture {fixture.name!r} (rag_enabled={rag_enabled}, run {run_index}) "
            f"raised {exc_qualname or exc_name!r}, expected "
            f"{fixture.expected_exception!r} -- the fixture is broken, fix "
            "evals/fixture_app before trusting these results"
        )

    explanation = None
    if response.status_code == 500:
        try:
            explanation = response.json().get("message")
        except ValueError:
            explanation = None

    # A missing, empty, or whitespace-only explanation is a generation
    # failure, not an explanation: it must never reach the judge.
    generation_failed = not (isinstance(explanation, str) and explanation.strip())

    call_record = {
        "fixture": fixture.name,
        "group": fixture.group,
        "rag_enabled": rag_enabled,
        "run_index": run_index,
        "explanation": explanation,
        "traceback": captured["traceback"],
        "latency_seconds": latency_seconds,
        "prompt_tokens": captured["prompt_tokens"],
        "completion_tokens": captured["completion_tokens"],
        "status_code": response.status_code,
        "generation_failed": generation_failed,
        "generation_error": captured["generation_error"],
    }
    if rag_enabled:
        call_record["retrieval"] = captured["retrieval"]
    return call_record, captured["exception"]


def run_all(fixtures, runs):
    """Two passes (RAG off, then RAG on) over every fixture, `runs` times
    each. Returns (calls, exceptions_by_fixture): the flat list of call
    records, and one representative captured exception per fixture name
    (for _build_judge_source -- any call's exception will do, since the
    fixture app is deterministic).
    """
    from django.test import Client, override_settings

    calls = []
    exceptions_by_fixture = {}
    for rag_enabled in (False, True):
        with override_settings(
            EXPLAIN_ERRORS_RAG_ENABLED=rag_enabled,
            EXPLAIN_ERRORS_RAG_INDEX_PATH=str(INDEX_PATH),
        ):
            client = Client(raise_request_exception=False)
            for fixture in fixtures:
                for run_index in range(runs):
                    call_record, exception = run_fixture(client, fixture, rag_enabled, run_index)
                    calls.append(call_record)
                    if exception is not None:
                        exceptions_by_fixture.setdefault(fixture.name, exception)
    return calls, exceptions_by_fixture


DEFAULT_JUDGE_CONCURRENCY = 8


def build_judge_segments(fixtures, exceptions_by_fixture):
    """{fixture_name: [JudgeSegment, ...]}, built once per fixture."""
    return {
        fixture.name: _judge_segments(fixture, exceptions_by_fixture.get(fixture.name))
        for fixture in fixtures
    }


def _source_texts_from_segments(segments_by_fixture):
    from evals.judge import format_source_section

    return {
        name: format_source_section([(s.label, s.content) for s in segments])
        for name, segments in segments_by_fixture.items()
    }


def judge_sources_record(source_texts, segments_by_fixture):
    """The results file's "judge_sources": what the judge was shown of each
    fixture's source, and where it is from."""
    return {
        name: {
            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "text": text,
            "spans": [
                [path, start, end]
                for segment in segments_by_fixture[name]
                for path, start, end in segment.spans
            ],
        }
        for name, text in source_texts.items()
    }


def build_judge_sources(fixtures, exceptions_by_fixture):
    """{fixture_name: source_text}: the formatted judge source section,
    built once per fixture. The same text goes to the judge for both sides
    of every comparison.
    """
    from evals.judge import format_source_section

    return {
        fixture.name: format_source_section(
            _build_judge_source(fixture, exceptions_by_fixture.get(fixture.name))
        )
        for fixture in fixtures
    }


def spans_intersect(a, b):
    """True when two (path, start_line, end_line) spans name the same file
    and their inclusive line ranges intersect."""
    a_path, a_start, a_end = a
    b_path, b_start, b_end = b
    if os.path.normpath(os.path.realpath(a_path)) != os.path.normpath(
        os.path.realpath(b_path)
    ):
        return False
    return a_start <= b_end and b_start <= a_end


def comparison_overlap(retrieval, segments):
    """"overlap" when a chunk RAG-on actually returned shares a file and an
    intersecting line range with any judge source segment, "no_overlap"
    when none does, "unknown" when either input is missing or malformed.
    """
    if (
        segments is None
        or not isinstance(retrieval, dict)
        or not isinstance(retrieval.get("candidates"), list)
    ):
        return "unknown"
    spans = [span for segment in segments for span in segment.spans]
    for candidate in retrieval["candidates"]:
        if not candidate.get("returned"):
            continue
        chunk = (candidate["file_path"], candidate["start_line"], candidate["end_line"])
        if any(spans_intersect(chunk, span) for span in spans):
            return "overlap"
    return "no_overlap"


def tag_overlap(judgments, calls, segments_by_fixture):
    """Set judgment["overlap"] from the RAG-on call with the same fixture and
    run_index. Anything missing (old-format calls, no segments) is "unknown".
    """
    on_calls = {
        (c.get("fixture"), c.get("run_index")): c
        for c in calls
        if c.get("rag_enabled")
    }
    for judgment in judgments:
        call = on_calls.get((judgment.get("fixture"), judgment.get("run_index")))
        retrieval = call.get("retrieval") if call is not None else None
        judgment["overlap"] = comparison_overlap(
            retrieval, (segments_by_fixture or {}).get(judgment.get("fixture"))
        )
    return judgments


def judge_all(
    fixtures,
    calls,
    exceptions_by_fixture,
    concurrency=1,
    seed=None,
    source_texts=None,
    positions=None,
    comparison_texts=None,
):
    """Pair up each fixture+run's RAG-off and RAG-on calls and judge them.
    Returns the list of judgment records, in fixture-then-run order whatever
    `concurrency` is.

    Every comparison's A/B position is drawn from the rng up front, in that
    order, before any judge call is made. Only the API calls then run
    concurrently (`concurrency` > 1), so position randomization does not
    depend on thread scheduling or on N. `concurrency=1` runs the calls
    inline, one at a time, like the original sequential loop.

    `source_texts` ({fixture_name: source_text}) is used as given when
    passed; otherwise it is built here with `build_judge_sources`.

    `positions` ({(fixture_name, run_index): rag_on_is_a}) holds the positions
    that are already settled. Nothing is drawn for those.

    `comparison_texts` ({(fixture_name, run_index): source_text}) holds the
    source for the comparisons that do not get their fixture's.
    """
    from evals.judge import compare, get_judge_client, get_judge_model

    if source_texts is None:
        source_texts = build_judge_sources(fixtures, exceptions_by_fixture)

    client = get_judge_client()
    model = get_judge_model()
    rng = random.Random(seed)

    calls_by_key = {(c["fixture"], c["rag_enabled"], c["run_index"]): c for c in calls}

    jobs = []
    for fixture in fixtures:
        source_text = source_texts[fixture.name]
        run_indices = sorted(
            {c["run_index"] for c in calls if c["fixture"] == fixture.name}
        )
        for run_index in run_indices:
            rag_on_is_a = (positions or {}).get((fixture.name, run_index))
            if rag_on_is_a is None:
                rag_on_is_a = rng.random() < 0.5
            jobs.append(
                {
                    "fixture": fixture,
                    "run_index": run_index,
                    "source_text": (comparison_texts or {}).get(
                        (fixture.name, run_index), source_text
                    ),
                    "off_call": calls_by_key[(fixture.name, False, run_index)],
                    "on_call": calls_by_key[(fixture.name, True, run_index)],
                    "rag_on_is_a": rag_on_is_a,
                }
            )

    def _judge(job):
        failed_sides = [
            side
            for side, call in (("rag_on", job["on_call"]), ("rag_off", job["off_call"]))
            if is_generation_failure(call)
        ]
        if failed_sides:
            return {
                "fixture": job["fixture"].name,
                "group": job["fixture"].group,
                "run_index": job["run_index"],
                "rag_on_is_a": job["rag_on_is_a"],
                "judge_failure": False,
                "judgment_skipped": True,
                "generation_failed_sides": failed_sides,
                "retries": 0,
                "in_flight_retries": 0,
            }
        judgment = compare(
            client,
            model,
            job["off_call"]["traceback"] or "",
            job["fixture"],
            job["source_text"],
            job["off_call"]["explanation"],
            job["on_call"]["explanation"],
            rag_on_is_a=job["rag_on_is_a"],
        )
        judgment["run_index"] = job["run_index"]
        return judgment

    if concurrency <= 1:
        return [_judge(job) for job in jobs]
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        # map() yields in submission order, so judgments keep job order.
        return list(pool.map(_judge, jobs))


# The synthetic fixtures' groups, and how the summary's win counts label them.
GROUP_LABELS = {"A": "A -- RAG predicted to help", "B": "B -- RAG predicted neutral"}


def tally_judgments(judgments, groups=tuple(GROUP_LABELS)):
    """Given a (possibly hand-built) list of judgment records, return win
    counts, per-question yes counts, and per-side claim counts, each split
    by fixture group.
    """
    from evals.judge import QUESTION_KEYS

    wins_by_group = {
        group: {"rag_on": 0, "rag_off": 0, "tie": 0} for group in groups
    }
    questions_by_group = {
        group: {
            "rag_on": {key: 0 for key in QUESTION_KEYS},
            "rag_off": {key: 0 for key in QUESTION_KEYS},
        }
        for group in groups
    }
    # Claim counts surface an all-empty judge run (every no_fabrication
    # derives to true because nothing was ever checked) without opening the
    # results JSON -- see compare()'s _explanation_states_specific_details
    # guard for the per-comparison version of the same concern.
    claim_counts_by_group = {
        group: {"rag_on": 0, "rag_off": 0} for group in groups
    }
    judge_failures = 0
    skipped_pairs = 0

    for judgment in judgments:
        if judgment.get("judgment_skipped"):
            # A side failed to generate; the judge never saw this pair, so it
            # counts toward no group's wins or ties.
            skipped_pairs += 1
            continue
        if judgment.get("judge_failure"):
            judge_failures += 1
            continue

        group = judgment["group"]
        wins_by_group[group][judgment["winner_side"]] += 1

        rag_on_is_a = judgment["rag_on_is_a"]
        rag_on_answers = judgment["a"] if rag_on_is_a else judgment["b"]
        rag_off_answers = judgment["b"] if rag_on_is_a else judgment["a"]
        for key in QUESTION_KEYS:
            if rag_on_answers[key]:
                questions_by_group[group]["rag_on"][key] += 1
            if rag_off_answers[key]:
                questions_by_group[group]["rag_off"][key] += 1

        claim_counts_by_group[group]["rag_on"] += len(rag_on_answers.get("claims") or [])
        claim_counts_by_group[group]["rag_off"] += len(rag_off_answers.get("claims") or [])

    return {
        "wins_by_group": wins_by_group,
        "question_yes_counts_by_group": questions_by_group,
        "claim_counts_by_group": claim_counts_by_group,
        "judge_failures": judge_failures,
        "skipped_pairs": skipped_pairs,
    }


OVERLAP_VALUES = ("overlap", "no_overlap")


def tally_overlap_split(judgments, groups=tuple(GROUP_LABELS)):
    """Raw counts of scored comparisons by fixture group and overlap, for
    wins, no_fabrication and points_to_fix_location. Skipped pairs and judge
    failures are excluded as in tally_judgments; scored comparisons without a
    known overlap count only toward "unknown".
    """

    def cell():
        return {
            "comparisons": 0,
            "wins": {"rag_on": 0, "rag_off": 0, "tie": 0},
            "no_fabrication": {"rag_on": 0, "rag_off": 0},
            "points_to_fix_location": {"rag_on": 0, "rag_off": 0},
        }

    by_group = {
        group: {value: cell() for value in OVERLAP_VALUES} for group in groups
    }
    unknown = 0
    for judgment in judgments:
        if judgment.get("judgment_skipped") or judgment.get("judge_failure"):
            continue
        overlap = judgment.get("overlap")
        if overlap not in OVERLAP_VALUES:
            unknown += 1
            continue
        target = by_group[judgment["group"]][overlap]
        target["comparisons"] += 1
        target["wins"][judgment["winner_side"]] += 1
        rag_on_is_a = judgment["rag_on_is_a"]
        on_answers = judgment["a"] if rag_on_is_a else judgment["b"]
        off_answers = judgment["b"] if rag_on_is_a else judgment["a"]
        for key in ("no_fabrication", "points_to_fix_location"):
            if on_answers[key]:
                target[key]["rag_on"] += 1
            if off_answers[key]:
                target[key]["rag_off"] += 1
    return {"by_group": by_group, "unknown": unknown}


def tally_generation(calls):
    """Count calls that produced no usable explanation."""
    return {
        "failures": sum(1 for c in calls if is_generation_failure(c)),
        "calls": len(calls),
    }


def tally_retries(judgments):
    """Total judge API retries across all comparisons (each judgment record
    also carries its own `retries`).
    """
    return sum(j.get("retries") or 0 for j in judgments)


def tally_in_flight_retries(judgments):
    """How many of those retries waited for the provider's in-flight budget."""
    return sum(j.get("in_flight_retries") or 0 for j in judgments)


def tally_latency(calls):
    result = {}
    for label, rag_enabled in (("rag_off", False), ("rag_on", True)):
        latencies = [c["latency_seconds"] for c in calls if c["rag_enabled"] == rag_enabled]
        if latencies:
            result[label] = {
                "mean_seconds": statistics.mean(latencies),
                "p50_seconds": statistics.median(latencies),
                "n": len(latencies),
            }
        else:
            result[label] = {"mean_seconds": None, "p50_seconds": None, "n": 0}
    return result


def tally_usage(calls):
    result = {}
    for label, rag_enabled in (("rag_off", False), ("rag_on", True)):
        subset = [c for c in calls if c["rag_enabled"] == rag_enabled]
        have_usage = any(c["prompt_tokens"] is not None for c in subset)
        if have_usage:
            prompt_tokens = sum(c["prompt_tokens"] or 0 for c in subset)
            completion_tokens = sum(c["completion_tokens"] or 0 for c in subset)
        else:
            prompt_tokens = completion_tokens = None
        result[label] = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
    return result


def tally_judge_usage(judgments):
    """Sum judge prompt/completion tokens across every judge call, including
    ones that ended in a judge_failure -- the API call still spent the
    tokens even when the response didn't parse. Separate from
    tally_usage(calls), which only covers the generator side.
    """
    have_usage = any(j.get("prompt_tokens") is not None for j in judgments)
    if have_usage:
        prompt_tokens = sum(j.get("prompt_tokens") or 0 for j in judgments)
        completion_tokens = sum(j.get("completion_tokens") or 0 for j in judgments)
    else:
        prompt_tokens = completion_tokens = None
    return {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}


def estimate_cost_usd(model, prompt_tokens, completion_tokens):
    pricing = PRICING_PER_1K_TOKENS.get(model)
    if pricing is None or prompt_tokens is None or completion_tokens is None:
        return None
    return (prompt_tokens / 1000) * pricing["prompt"] + (
        completion_tokens / 1000
    ) * pricing["completion"]


def judge_failure_banner(judgments):
    """The first line of the summary of a run with judge failures, or None if
    it had none. The workflows look for its first two words.
    """
    judged = [j for j in judgments if not j.get("judgment_skipped")]
    failures = sum(bool(j.get("judge_failure")) for j in judged)
    if not failures:
        return None
    return (
        f"JUDGE FAILURES: {failures} of {len(judged)} comparisons have no verdict. "
        "This run is incomplete."
    )


def exit_status(results_path):
    """The status to exit with after main() returned `results_path`: 1 if the
    file has a judge failure. None is a run that had nothing to do.
    """
    if results_path is None:
        return 0
    results = json.loads(results_path.read_text(encoding="utf-8"))
    return 1 if judge_failure_banner(results.get("judgments", [])) else 0


def print_timing(timing, judgments):
    print()
    print("Wall-clock time by phase:")
    print(f"  generator: {timing['generator_seconds']:.1f}s (sequential)")
    print(
        f"  judge: {timing['judge_seconds']:.1f}s "
        f"(concurrency {timing['judge_concurrency']}, "
        f"{tally_retries(judgments)} retries)"
    )


def print_summary(
    fixtures,
    calls,
    judgments,
    generator_model,
    judge_model,
    timing=None,
    group_labels=GROUP_LABELS,
    tallied=None,
    split=None,
    arms=None,
):
    """Print the tallies, timing, latency and cost of a run.

    `tallied` and `split` are what tally_judgments() and tally_overlap_split()
    return, for a caller whose groups are not the synthetic ones. `tallied` has
    an entry for each group in `group_labels`.

    `arms` are the names to print for the rag_on and the rag_off side, for a
    caller that compares something else than RAG-on and RAG-off.
    """
    on, off = arms or ("rag_on", "rag_off")
    on_title, off_title = (f"arm {on}", f"arm {off}") if arms else ("RAG-on", "RAG-off")
    if tallied is None:
        tallied = tally_judgments(judgments, group_labels)
    if split is None:
        split = tally_overlap_split(judgments, group_labels)
    latency = tally_latency(calls)
    usage = tally_usage(calls)
    judge_usage = tally_judge_usage(judgments)

    banner = judge_failure_banner(judgments)
    if banner:
        print(banner)
    print()
    print(f"generator: {generator_model}   judge: {judge_model}")
    print(f"fixtures: {len(fixtures)}   calls: {len(calls)}   judgments: {len(judgments)}")
    judge_failures = tallied["judge_failures"]
    skipped_pairs = tallied["skipped_pairs"]
    generation = tally_generation(calls)
    print(f"Generation failures: {generation['failures']} of {generation['calls']} calls")
    print(f"Skipped pairs (generation failure, not judged): {skipped_pairs}")
    if judge_failures:
        print(f"judge failures: {judge_failures}")
    in_flight_retries = tally_in_flight_retries(judgments)
    if in_flight_retries:
        print(
            f"In-flight budget retries: {in_flight_retries} (judge requests that had to wait "
            "for credit held by others; lower --judge-concurrency to avoid them)"
        )

    # A judge that failed on more than a third of its calls didn't produce a
    # reliable sample -- printing win tallies from what's left reads as a
    # finding when it's really a partial run. See evals/README.md.
    judged = len(judgments) - skipped_pairs
    failure_fraction = (judge_failures / judged) if judged else 0.0
    # Every pair skipped for a generation failure leaves nothing to tally.
    all_skipped = bool(judgments) and judged == 0
    incomplete = all_skipped or failure_fraction > 1 / 3

    if all_skipped:
        print()
        print(
            f"RUN INCOMPLETE: all {skipped_pairs} pair(s) were skipped for "
            "generation failures -- nothing was judged. Not printing win tallies."
        )
    elif incomplete:
        error_counts = Counter(
            j["error"] for j in judgments if j.get("judge_failure") and j.get("error")
        )
        most_common = error_counts.most_common(1)
        most_common_error = most_common[0][0] if most_common else "(no error captured)"
        print()
        print(
            f"RUN INCOMPLETE: {judge_failures}/{judged} judge calls failed "
            "(more than a third) -- win tallies would represent a partial "
            "sample, not a result. Not printing them."
        )
        print(f"Most common judge error: {most_common_error}")
    else:
        print()
        print("Wins by group (this is the headline, not the aggregate):")
        for group, label in group_labels.items():
            w = tallied["wins_by_group"][group]
            total = w["rag_on"] + w["rag_off"] + w["tie"]
            print(
                f"  Group {label}: {on_title} {w['rag_on']}, {off_title} {w['rag_off']}, "
                f"tie {w['tie']}  (of {total})"
            )

        print()
        print("Per-question yes counts by group:")
        for group in group_labels:
            print(f"  Group {group}:")
            q = tallied["question_yes_counts_by_group"][group]
            for key in q["rag_on"]:
                print(f"    {key:24} {on}={q['rag_on'][key]:<4} {off}={q['rag_off'][key]}")

        print()
        print("Claims recorded per side (0 across the board means the judge never checked):")
        for group in group_labels:
            c = tallied["claim_counts_by_group"][group]
            print(f"  Group {group}: {on}={c['rag_on']:<4} {off}={c['rag_off']}")

        print()
        print(
            "Split by overlap with the judge source (PROVISIONAL: the judge is "
            "not yet calibrated; raw counts):"
        )
        for group, cells in split["by_group"].items():
            for value in OVERLAP_VALUES:
                cell = cells[value]
                w = cell["wins"]
                nf = cell["no_fabrication"]
                pf = cell["points_to_fix_location"]
                print(
                    f"  Group {group} {value}: comparisons={cell['comparisons']} "
                    f"wins {on}={w['rag_on']} {off}={w['rag_off']} tie={w['tie']}; "
                    f"no_fabrication yes {on}={nf['rag_on']} {off}={nf['rag_off']}; "
                    f"points_to_fix_location yes {on}={pf['rag_on']} {off}={pf['rag_off']}"
                )
        print(f"  unknown overlap (excluded from the cells above): {split['unknown']}")

    if timing is not None:
        print_timing(timing, judgments)

    print()
    print("Latency:")
    for name, side in ((off, "rag_off"), (on, "rag_on")):
        stats = latency[side]
        if stats["n"]:
            print(
                f"  {name}: mean {stats['mean_seconds']:.2f}s, "
                f"p50 {stats['p50_seconds']:.2f}s (n={stats['n']})"
            )
        else:
            print(f"  {name}: no calls")

    print()
    print("Token usage:")
    print("  Generator:")
    generator_cost_total = 0.0
    have_generator_cost = False
    for name, side in ((off, "rag_off"), (on, "rag_on")):
        u = usage[side]
        if u["prompt_tokens"] is None:
            print(f"    {name}: not captured")
            continue
        cost = estimate_cost_usd(generator_model, u["prompt_tokens"], u["completion_tokens"])
        cost_str = f"(~${cost:.4f})" if cost is not None else "(no pricing entry for this model)"
        print(
            f"    {name}: prompt={u['prompt_tokens']} completion={u['completion_tokens']} "
            f"{cost_str}"
        )
        if cost is not None:
            generator_cost_total += cost
            have_generator_cost = True
    if have_generator_cost:
        print(f"    generator cost: ~${generator_cost_total:.4f}")

    print("  Judge:")
    judge_cost = None
    if judge_usage["prompt_tokens"] is None:
        print("    not captured")
    else:
        judge_cost = estimate_cost_usd(
            judge_model, judge_usage["prompt_tokens"], judge_usage["completion_tokens"]
        )
        cost_str = f"(~${judge_cost:.4f})" if judge_cost is not None else "(no pricing entry for this model)"
        print(
            f"    prompt={judge_usage['prompt_tokens']} completion={judge_usage['completion_tokens']} "
            f"{cost_str}"
        )
        if judge_cost is not None:
            print(f"    judge cost: ~${judge_cost:.4f}")

    if have_generator_cost or judge_cost is not None:
        combined = generator_cost_total + (judge_cost or 0.0)
        print(f"  estimated total (generator + judge): ~${combined:.4f}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs", type=int, default=1, help="repeat every fixture N times (default 1)"
    )
    parser.add_argument(
        "--fixture",
        action="append",
        default=None,
        help="run only this fixture, by name, for debugging (repeatable)",
    )
    parser.add_argument(
        "--judge-concurrency",
        type=int,
        default=DEFAULT_JUDGE_CONCURRENCY,
        help="judge comparisons in flight at once (default "
        f"{DEFAULT_JUDGE_CONCURRENCY}; 1 judges one at a time). The generator "
        "phase is always sequential.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="seed the A/B position draws, to make assignments reproducible",
    )
    args = parser.parse_args(argv)
    if args.judge_concurrency < 1:
        parser.error("--judge-concurrency must be at least 1")

    _setup_django()

    from evals.fixtures import FIXTURES, FIXTURES_BY_NAME

    if args.fixture is not None:
        for name in args.fixture:
            if name not in FIXTURES_BY_NAME:
                parser.error(f"no fixture named {name!r}")
        fixtures = [FIXTURES_BY_NAME[name] for name in args.fixture]
    else:
        fixtures = FIXTURES

    from django.conf import settings

    generator_model = getattr(settings, "OPENAI_MODEL", "gpt-6-luna")

    print("Resetting fixture app database...")
    _reset_database()

    print(f"Building RAG index against {FIXTURE_APP_DIR} ...")
    index_result = _build_rag_index()
    print(
        f"Indexed {index_result['chunks_embedded']} chunks from "
        f"{index_result['files_scanned']} files."
    )

    print(f"Running {len(fixtures)} fixture(s) x {args.runs} run(s) x 2 (RAG off/on)...")
    generator_start = time.perf_counter()
    calls, exceptions_by_fixture = run_all(fixtures, args.runs)
    generator_seconds = time.perf_counter() - generator_start

    print(f"Judging (concurrency {args.judge_concurrency})...")
    judge_start = time.perf_counter()
    segments_by_fixture = build_judge_segments(fixtures, exceptions_by_fixture)
    source_texts = _source_texts_from_segments(segments_by_fixture)
    judgments = judge_all(
        fixtures,
        calls,
        exceptions_by_fixture,
        concurrency=args.judge_concurrency,
        seed=args.seed,
        source_texts=source_texts,
    )
    judge_seconds = time.perf_counter() - judge_start
    tag_overlap(judgments, calls, segments_by_fixture)
    timing = {
        "generator_seconds": generator_seconds,
        "judge_seconds": judge_seconds,
        "judge_concurrency": args.judge_concurrency,
    }

    from evals.judge import get_judge_model

    judge_model = get_judge_model()

    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    results = {
        "timestamp": timestamp,
        "git_sha": _git_sha(),
        "generator_model": generator_model,
        "judge_model": judge_model,
        "runs": args.runs,
        "seed": args.seed,
        "timing": timing,
        "judge_retries_total": tally_retries(judgments),
        "judge_sources": judge_sources_record(source_texts, segments_by_fixture),
        "overlap_split": tally_overlap_split(judgments),
        "calls": calls,
        "judgments": judgments,
    }

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = RESULTS_DIR / f"{timestamp}.json"
    out_path.write_text(json.dumps(results, indent=2))
    print(f"\nWrote {out_path}")

    print_summary(fixtures, calls, judgments, generator_model, judge_model, timing)

    return out_path


if __name__ == "__main__":
    sys.exit(exit_status(main()))
