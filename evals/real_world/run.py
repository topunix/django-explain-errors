#!/usr/bin/env python
"""Explain the recorded tracebacks of the real-world fixtures, without and with
RAG.

    python evals/real_world/run.py --runs N [--fixture NAME]

Costs money: it calls the embeddings and the chat API. How it works is in
"Real-world fixtures" in evals/METHODOLOGY.md. It makes no judge call.
"""
import argparse
import datetime
import json
import os
import sys
from collections import namedtuple
from importlib.util import find_spec
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.real_world.audit import audit, fails, report  # noqa: E402
from evals.real_world.fetch import CHECKOUTS_DIR, FetchError, fetch_source  # noqa: E402
from evals.real_world.frames import (  # noqa: E402
    check_lines,
    describe_frames,
    drifted_lines,
    map_frames,
)
from evals.real_world.loader import FIXTURES_DIR, FixtureError, load_fixtures  # noqa: E402
from evals.real_world.replay import build_exception, record_call  # noqa: E402
from evals.run import RESULTS_DIR, _git_sha  # noqa: E402

# One fixture with its source fetched and audited.
Prepared = namedtuple("Prepared", ["fixture", "checkout", "mapped", "checks"])


def _setup_django():
    """Settings for the package alone. There is no Django project here: that of
    the traceback is never run.
    """
    import django
    from django.conf import settings

    settings.configure(
        DEBUG=True,  # the middleware does nothing without it
        INSTALLED_APPS=["explain_errors"],
        # `or`, because a workflow passes an empty value for an input left blank.
        OPENAI_MODEL=os.environ.get("OPENAI_MODEL") or "gpt-6-luna",
    )
    django.setup()


def prepare(fixture, checkouts_dir):
    """Fetch and audit the fixture's source. Exits on a finding that rules the
    fixture out.
    """
    checkout = fetch_source(fixture.repo_url, fixture.pre_fix_sha, checkouts_dir)
    findings = audit(fixture, checkout)
    if fails(findings):
        sys.exit("\n".join([f"{fixture.name}: failed the audit", *report(findings)]))
    mapped = map_frames(fixture, checkout)
    checks = check_lines(mapped, checkout)
    for line in describe_frames(mapped, checks):
        print(f"{fixture.name}: {line}")
    return Prepared(fixture, checkout, mapped, checks)


def replay(middleware, prepared, index, runs):
    """The records of `runs` calls without RAG, then as many with it."""
    from django.test import override_settings

    from evals.real_world.index import index_settings

    fixture, checkout, mapped, _ = prepared
    exception = build_exception(fixture, mapped, checkout)
    calls = []
    for rag_enabled in (False, True):
        with override_settings(
            EXPLAIN_ERRORS_RAG_ENABLED=rag_enabled,
            **index_settings(fixture, checkout, index.path),
        ):
            calls += [
                record_call(middleware, fixture, mapped, exception, rag_enabled, run_index)
                for run_index in range(runs)
            ]
    return calls


def fixture_record(prepared, index):
    """What the results file says about a fixture, apart from its calls."""
    fixture, _, mapped, checks = prepared
    drifted = drifted_lines(checks)
    return {
        "repo_url": fixture.repo_url,
        "commit": fixture.pre_fix_sha,
        "frames": {
            "total": len(mapped),
            "mapped": sum(path is not None for _, path, _ in mapped),
            "unmapped": [
                {
                    "file": frame.file,
                    "line": frame.line,
                    "function": frame.function,
                    "candidates": candidates,
                }
                for frame, path, candidates in mapped
                if path is None
            ],
        },
        "line_drift": {
            "matches": len(checks) - len(drifted),
            "mismatches": [check._asdict() for check in drifted],
        },
        "index": {
            "files": index.files,
            "chunks": index.chunks,
            "chunks_near_token_limit": index.near_limit,
            "estimated_cost_usd": index.cost,
            "reused": index.reused,
        },
    }


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--runs", type=int, default=1, help="calls per fixture, without and with RAG (default 1)"
    )
    parser.add_argument(
        "--fixture", action="append", metavar="NAME", help="only this fixture (repeatable)"
    )
    parser.add_argument(
        "--allow-index-cost", action="store_true",
        help="build an index even if its estimated cost is above the cap",
    )
    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    return parser, args


def _select(fixtures, names, parser):
    """The fixtures called `names`, or all of them if there are no names."""
    if not names:
        return fixtures
    unknown = set(names) - {fixture.name for fixture in fixtures}
    if unknown:
        parser.error(f"no fixture named {', '.join(sorted(unknown))}")
    return [fixture for fixture in fixtures if fixture.name in names]


def _write_results(results, results_dir):
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f"real-world-{results['timestamp']}.json"
    path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return path


def _print_summary(calls):
    failed = sum(call["generation_failed"] for call in calls)
    print(f"\n{len(calls)} calls, {failed} without an explanation")
    ungrounded = sum(call["rag_enabled"] and call["retrieval"] is None for call in calls)
    if ungrounded:
        print(f"Retrieval failed in {ungrounded} RAG-on calls, which had the traceback alone")


def main(
    argv=None, fixtures_dir=FIXTURES_DIR, checkouts_dir=CHECKOUTS_DIR, results_dir=RESULTS_DIR
):
    """Returns the path of the results file, or None if there are no fixtures."""
    parser, args = _parse_args(argv)
    try:
        fixtures = load_fixtures(fixtures_dir)
    except FixtureError as exc:
        sys.exit(str(exc))
    if not fixtures:
        print(f"No real-world fixtures in {fixtures_dir}. Nothing to do.")
        return None
    fixtures = _select(fixtures, args.fixture, parser)

    _setup_django()
    from evals.real_world.index import IndexBuildError, get_index
    from explain_errors.middleware import ExplainErrorsMiddleware
    from explain_errors.rag.indexer import get_embed_model

    if find_spec("sqlite_vec") is None:
        sys.exit("sqlite-vec is not installed. Run: pip install -e '.[rag]'")
    try:
        middleware = ExplainErrorsMiddleware(get_response=None)
    except ValueError as exc:  # no API key
        sys.exit(str(exc))
    # Everything that can stop the run comes before the first explanation.
    try:
        prepared = [prepare(fixture, checkouts_dir) for fixture in fixtures]
        indexes = [
            get_index(fixture, checkout, args.allow_index_cost)
            for fixture, checkout, _, _ in prepared
        ]
    except (FetchError, IndexBuildError) as exc:
        sys.exit(str(exc))

    calls = []
    for one, index in zip(prepared, indexes):
        calls += replay(middleware, one, index, args.runs)

    now = datetime.datetime.now(datetime.timezone.utc)
    results = {
        "fixture_set": "real_world",
        "timestamp": now.strftime("%Y%m%dT%H%M%SZ"),
        "git_sha": _git_sha(),
        "generator_model": middleware.model,
        "embedding_model": get_embed_model(),
        "runs": args.runs,
        "fixtures": {
            one.fixture.name: fixture_record(one, index)
            for one, index in zip(prepared, indexes)
        },
        "calls": calls,
    }
    out_path = _write_results(results, results_dir)
    _print_summary(calls)
    print(f"Wrote {out_path}")
    return out_path


if __name__ == "__main__":
    main()
