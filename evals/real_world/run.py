#!/usr/bin/env python
"""Explain the recorded tracebacks of the real-world fixtures in several arms,
which by default are without and with RAG, and have the judge compare them.

    python evals/real_world/run.py --runs N [--arms LIST] [--fixture NAME] [--no-judge]

Costs money: it calls the embeddings and the chat API, and the judge. How it
works is in "Real-world fixtures" in evals/METHODOLOGY.md.

    python evals/real_world/run.py --rejudge PATH [--rejudge-all]

judges the explanations in a saved results file again, and calls nothing but the
judge.
"""
import argparse
import datetime
import json
import os
import sys
import time
from collections import namedtuple
from importlib.util import find_spec
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.judge import get_judge_client, get_judge_model  # noqa: E402
from evals.real_world.arms import (  # noqa: E402
    ARMS,
    DEFAULT_ARMS,
    OFF,
    arms_of,
    comparisons,
    parse_arms,
)
from evals.real_world.audit import audit, fails, report  # noqa: E402
from evals.real_world.fetch import CHECKOUTS_DIR, FetchError, fetch_source  # noqa: E402
from evals.real_world.frames import (  # noqa: E402
    check_lines,
    describe_frames,
    drifted_lines,
    map_frames,
)
from evals.real_world.judging import (  # noqa: E402
    GROUP_LABELS,
    OVERALL,
    JudgeSourceError,
    ToJudge,
    check_no_fix_lines,
    describe_arms,
    judge_comparisons,
    judge_segments,
    pair_contexts,
    tally_comparisons,
    tally_retrieval,
)
from evals.real_world.loader import FIXTURES_DIR, FixtureError, load_fixtures  # noqa: E402
from evals.real_world.rejudge import (  # noqa: E402
    RejudgeError,
    check_judge_model,
    check_judge_sources,
    load_results,
    merge_judgments,
    pair_of,
    pairs_to_judge,
    recorded_fixtures,
    recorded_positions,
    relocate_retrieval,
    saved_comparisons,
)
from evals.real_world.replay import arm_pins, build_exception, record_call  # noqa: E402
from evals.run import (  # noqa: E402
    DEFAULT_JUDGE_CONCURRENCY,
    RESULTS_DIR,
    _git_sha,
    _source_texts_from_segments,
    exit_status,
    judge_failure_banner,
    judge_sources_record,
    print_summary,
    print_timing,
)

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


def _segments(prepared):
    """What the judge is shown of each fixture's source, by fixture name."""
    return {
        fixture.name: judge_segments(fixture, checkout, mapped)
        for fixture, checkout, mapped, _ in prepared
    }


def check_pins(prepared, arms):
    """Raise JudgeSourceError if a pin of any of `arms` has a line of the fix. The
    audit does not see to that: a frame can be in a file that is not indexed.
    """
    for fixture, checkout, mapped, _ in prepared:
        texts = [pin["chunk_text"] for arm in arms for pin in arm_pins(arm, mapped, checkout)]
        check_no_fix_lines(fixture, texts, "LEAK in a pin")


def replay(middleware, prepared, index, arms, runs):
    """The records of `runs` calls in each of `arms`, one arm after the other."""
    from django.test import override_settings

    from evals.real_world.index import index_settings

    fixture, checkout, mapped, _ = prepared
    exception = build_exception(fixture, mapped, checkout)
    calls = []
    for arm in arms:
        with override_settings(
            # Also in an arm that pins source and does not retrieve: the middleware
            # only builds the source section with RAG on.
            EXPLAIN_ERRORS_RAG_ENABLED=arm != OFF,
            **index_settings(fixture, checkout, index.path),
        ):
            calls += [
                record_call(middleware, fixture, mapped, checkout, exception, arm, run_index)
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
            "estimated_cost_usd": index.cost,
            "reused": index.reused,
        },
    }


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--runs", type=int, help="calls per fixture and arm (default 1)")
    parser.add_argument(
        "--arms", type=parse_arms, metavar="LIST",
        help=f"comma-separated arms, the baseline first: any of {', '.join(ARMS)} "
        f"(default {','.join(DEFAULT_ARMS)})",
    )
    parser.add_argument(
        "--fixture", action="append", metavar="NAME", help="only this fixture (repeatable)"
    )
    parser.add_argument(
        "--allow-index-cost", action="store_true",
        help="build an index even if its estimated cost is above the cap",
    )
    parser.add_argument(
        "--no-judge", dest="judge", action="store_false",
        help="only explain: no judge call, no tallies",
    )
    parser.add_argument(
        "--judge-concurrency", type=int, default=DEFAULT_JUDGE_CONCURRENCY, metavar="N",
        help=f"judge comparisons in flight at once (default {DEFAULT_JUDGE_CONCURRENCY})",
    )
    parser.add_argument(
        "--seed", type=int, help="seed the draws of which explanation the judge sees first"
    )
    parser.add_argument(
        "--rejudge", metavar="PATH",
        help="explain nothing: judge the pairs in this results file that have no verdict",
    )
    parser.add_argument(
        "--rejudge-all", action="store_true",
        help="with --rejudge, judge every pair in the file that has two explanations",
    )
    args = parser.parse_args(argv)
    if args.rejudge is None:
        if args.rejudge_all:
            parser.error("--rejudge-all needs --rejudge")
    else:
        given = [option for option, is_given in (
            ("--runs", args.runs is not None),
            ("--arms", args.arms is not None),
            ("--fixture", args.fixture),
            ("--no-judge", not args.judge),
            ("--allow-index-cost", args.allow_index_cost),
        ) if is_given]
        if given:
            parser.error(f"--rejudge cannot be combined with {', '.join(given)}")
    if args.runs is None:
        args.runs = 1
    if args.arms is None:
        args.arms = DEFAULT_ARMS
    if args.judge and len(args.arms) < 2:
        parser.error("--arms needs two arms or more to compare, or --no-judge")
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.judge_concurrency < 1:
        parser.error("--judge-concurrency must be at least 1")
    return parser, args


def _select(fixtures, names, parser):
    """The fixtures called `names`, or all of them if there are no names."""
    if not names:
        return fixtures
    unknown = set(names) - {fixture.name for fixture in fixtures}
    if unknown:
        parser.error(f"no fixture named {', '.join(sorted(unknown))}")
    return [fixture for fixture in fixtures if fixture.name in names]


def _results_path(results_dir, timestamp):
    return results_dir / f"real-world-{timestamp}.json"


def _new_timestamp(results_dir):
    """The time, once it is one that no results file has yet."""
    while True:
        now = datetime.datetime.now(datetime.timezone.utc)
        timestamp = now.strftime("%Y%m%dT%H%M%SZ")
        if not _results_path(results_dir, timestamp).exists():
            return timestamp
        time.sleep(0.1)


def _write_results(results, results_dir):
    results_dir.mkdir(parents=True, exist_ok=True)
    path = _results_path(results_dir, results["timestamp"])
    path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return path


def judge(fixtures, compared, segments, args, generator_seconds):
    """Have the judge compare the explanations in `compared`, which is as for
    judge_comparisons(). Returns the judgments by comparison, and what else that
    adds to the results.
    """
    print(f"Judging (concurrency {args.judge_concurrency})...")
    start = time.perf_counter()
    judged = judge_comparisons(fixtures, compared, segments, args.judge_concurrency, args.seed)
    return judged, {
        "judge_model": get_judge_model(),
        "seed": args.seed,
        "timing": {
            "generator_seconds": generator_seconds,
            "judge_seconds": time.perf_counter() - start,
            "judge_concurrency": args.judge_concurrency,
        },
        "judge_sources": _judge_sources(segments),
    }


def _judge_sources(segments):
    return judge_sources_record(_source_texts_from_segments(segments), segments)


def _judged_results(judged, calls):
    """What the results file has of `judged`, {Comparison: judgments}."""
    return {
        "tallies": tally_comparisons(judged, calls),
        "judgments": [judgment for judgments in judged.values() for judgment in judgments],
    }


def rejudge(args, fixtures, checkouts_dir):
    """Judge pairs of explanations in the results file `args.rejudge` again.
    Returns new results, or None if there is no pair to judge. Raises
    RejudgeError, FetchError or JudgeSourceError before anything is paid for.
    """
    saved = load_results(args.rejudge)
    parts = saved_comparisons(saved)
    pairs = {
        comparison: pairs_to_judge(part, args.rejudge_all) for comparison, part in parts.items()
    }
    if not any(pairs.values()):
        print(f"Every pair in {args.rejudge} has a verdict or lacks an explanation. Nothing to do.")
        return None
    fixtures = recorded_fixtures(saved, fixtures)
    try:
        get_judge_client()
        judge_model = get_judge_model()
    except ValueError as exc:
        raise RejudgeError(str(exc)) from exc
    if not args.rejudge_all:
        check_judge_model(saved, judge_model)

    prepared = [prepare(fixture, checkouts_dir) for fixture in fixtures]
    segments = _segments(prepared)
    judge_sources = _judge_sources(segments)
    check_judge_sources(saved, judge_sources)

    checkouts = {one.fixture.name: one.checkout for one in prepared}
    has_contexts = pair_contexts(saved["calls"]) is not None
    if not has_contexts:
        print("The file does not say what the prompts carried: judging on the fixed source alone.")
    compared = {
        comparison: ToJudge(
            calls=[
                relocate_retrieval(call, checkouts[call["fixture"]])
                for call in part["calls"] if pair_of(call) in pairs[comparison]
            ],
            positions=recorded_positions(part),
            contexts=pair_contexts(part["calls"]) if has_contexts else None,
        )
        for comparison, part in parts.items()
    }
    # Nothing is explained here. A file made with --no-judge has no timing.
    generator_seconds = saved.get("timing", {}).get("generator_seconds", 0.0)
    judged, added = judge(fixtures, compared, segments, args, generator_seconds)
    merged = {
        comparison: merge_judgments(part, judged[comparison]) for comparison, part in parts.items()
    }
    count = sum(
        not judgment.get("judgment_skipped")
        for judgments in judged.values() for judgment in judgments
    )
    print(f"Judged {count} of the {sum(map(len, merged.values()))} pairs in {args.rejudge}")
    return {
        **saved,
        **added,
        # The seed of the recorded positions, and the spans on the machine that
        # the recorded retrievals are from.
        "seed": saved.get("seed", args.seed),
        "judge_sources": saved.get("judge_sources", judge_sources),
        **_judged_results(merged, saved["calls"]),
        "rejudged_from": {
            "file": Path(args.rejudge).name,
            "timestamp": saved["timestamp"],
            "git_sha": _git_sha(),
            "mode": "all" if args.rejudge_all else "failures",
            "rejudged": count,
        },
    }


def _finish(results, results_dir):
    """Write `results` to a file of their own, then print them. Returns its path."""
    out_path = _write_results(results, results_dir)
    _print_results(results)
    print(f"\nWrote {out_path}")
    return out_path


def _print_results(results):
    calls = results["calls"]
    print("\nReal-world fixtures. Do not merge these numbers with the synthetic set's.")
    for name, record in results["fixtures"].items():
        frames, drift = record["frames"], record["line_drift"]
        print(
            f"  {name}: {frames['mapped']} of {frames['total']} frames mapped to the source; "
            f"recorded lines: {drift['matches']} match it, {len(drift['mismatches'])} drifted"
        )
    if arms_of(calls) != DEFAULT_ARMS:
        _print_arms(results)
        return
    retrieval = tally_retrieval(calls)
    print(
        f"Retrieval failures: {retrieval['failures']} of {retrieval['calls']} RAG-on calls, "
        "which had the traceback alone"
    )
    if "judgments" not in results:
        failed = sum(call["generation_failed"] for call in calls)
        print(f"Generation failures: {failed} of {len(calls)} calls. Nothing was judged.")
        return
    tallies = results["tallies"]
    print_summary(
        results["fixtures"], calls, results["judgments"],
        results["generator_model"], results["judge_model"], results["timing"],
        group_labels={**GROUP_LABELS, OVERALL: OVERALL},
        tallied=tallies, split=tallies["overlap_split"],
    )


def _print_arms(results):
    """What _print_results() prints for other arms than the default ones."""
    calls, judgments = results["calls"], results.get("judgments")
    print("By arm:")
    for line in describe_arms(calls):
        print(f"  {line}")
    if judgments is None:
        print("Nothing was judged.")
        return
    compared = comparisons(arms_of(calls))
    is_only = len(compared) == 1
    # Each summary has the banner too, for its own comparison.
    banner = judge_failure_banner(judgments)
    if banner and not is_only:
        print(banner)
    for comparison in compared:
        tallies = results["tallies"] if is_only else results["tallies"][comparison.key]
        print(f"\n== Arm {comparison.candidate} against arm {comparison.baseline}, the baseline ==")
        print_summary(
            results["fixtures"], comparison.as_sides(calls), comparison.judgments_in(judgments),
            results["generator_model"], results["judge_model"],
            group_labels={**GROUP_LABELS, OVERALL: OVERALL},
            tallied=tallies, split=tallies["overlap_split"], arms=comparison,
        )
    print_timing(results["timing"], judgments)


def main(
    argv=None, fixtures_dir=FIXTURES_DIR, checkouts_dir=CHECKOUTS_DIR, results_dir=RESULTS_DIR
):
    """Returns the path of the results file, or None if there was nothing to do."""
    parser, args = _parse_args(argv)
    try:
        fixtures = load_fixtures(fixtures_dir)
    except FixtureError as exc:
        sys.exit(str(exc))
    if args.rejudge is not None:
        _setup_django()
        try:
            results = rejudge(args, fixtures, checkouts_dir)
        except (RejudgeError, FetchError, JudgeSourceError) as exc:
            sys.exit(str(exc))
        if results is None:
            return None
        results["timestamp"] = _new_timestamp(results_dir)
        return _finish(results, results_dir)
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
    # Everything that can stop the run comes before the first explanation.
    try:
        middleware = ExplainErrorsMiddleware(get_response=None)
        if args.judge:
            get_judge_client()
            get_judge_model()
    except ValueError as exc:  # no API key, or no judge model
        sys.exit(str(exc))
    try:
        prepared = [prepare(fixture, checkouts_dir) for fixture in fixtures]
        check_pins(prepared, args.arms)
        if args.judge:
            segments = _segments(prepared)
        indexes = [
            get_index(fixture, checkout, args.allow_index_cost)
            for fixture, checkout, _, _ in prepared
        ]
    except (FetchError, JudgeSourceError, IndexBuildError) as exc:
        sys.exit(str(exc))

    start = time.perf_counter()
    calls = []
    for one, index in zip(prepared, indexes):
        calls += replay(middleware, one, index, args.arms, args.runs)
    generator_seconds = time.perf_counter() - start

    results = {
        "fixture_set": "real_world",
        "timestamp": _new_timestamp(results_dir),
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
    if args.judge:
        compared = {}
        for comparison in comparisons(args.arms):
            own_calls = comparison.calls_in(calls)
            compared[comparison] = ToJudge(
                calls=own_calls, positions={}, contexts=pair_contexts(own_calls)
            )
        judged, added = judge(fixtures, compared, segments, args, generator_seconds)
        results.update(**added, **_judged_results(judged, calls))
    return _finish(results, results_dir)


if __name__ == "__main__":
    sys.exit(exit_status(main()))
