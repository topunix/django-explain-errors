#!/usr/bin/env python
"""Report where each expected fix location landed in the pins and the retrieval of
the RAG-on calls of a saved real-world results file, as markdown, arm by arm.

    python evals/real_world/fix_locations.py PATH

It calls no model. It reads each fixture's source, which is fetched on first use.
"""
import argparse
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.real_world.arms import RETRIEVING_ARMS, arm_of, arms_of  # noqa: E402
from evals.real_world.fetch import CHECKOUTS_DIR, FetchError, fetch_source  # noqa: E402
from evals.real_world.judging import fix_location_spans, judge_fixture  # noqa: E402
from evals.real_world.loader import FIXTURES_DIR, FixtureError, load_fixtures  # noqa: E402
from evals.real_world.rejudge import (  # noqa: E402
    RejudgeError,
    load_results,
    recorded_fixtures,
    relocate_retrieval,
)
from evals.run import spans_intersect  # noqa: E402

# Where a location landed in the pins that a call's prompt carried or in its
# retrieval, the best first.
STATES = ("pinned", "retrieved", "dropped by dedup", "ranking miss", "recall miss", "no record")

# The same for a call of an arm that pins source and does not retrieve.
PIN_STATES = ("pinned", "not pinned")

# In the functions that count, `spans` is
# {fixture: {location: [(path, start_line, end_line), ...]}}, with the paths as
# the calls' candidates and pins have them.


def matching_candidates(call, spans):
    """The recorded candidates of `call` that are in the file of one of a
    location's `spans` and have a line of it.
    """
    retrieval = call.get("retrieval") or {}
    return [
        candidate for candidate in retrieval.get("candidates", [])
        if any(
            spans_intersect(
                (candidate["file_path"], candidate["start_line"], candidate["end_line"]), span
            )
            for span in spans
        )
    ]


def carried_pins(call):
    """The pins of `call` that its prompt had room for, whole or cut."""
    carried = [
        [chunk["path"], chunk["start_line"], chunk["end_line"]]
        for chunk in call.get("context", [])
    ]
    return [pin for pin in call.get("pinned", []) if pin in carried]


def _retrieves(call):
    return arm_of(call) in RETRIEVING_ARMS


def possible_states(call):
    """The states that a location can have in a RAG-on `call`, the best first."""
    return STATES if _retrieves(call) else PIN_STATES


def landing_state(call, spans):
    """The one of possible_states() for a location with these `spans` in `call`."""
    if any(spans_intersect(pin, span) for pin in carried_pins(call) for span in spans):
        return "pinned"
    if not _retrieves(call):
        return "not pinned"
    if not call.get("retrieval"):
        return "no record"
    matches = matching_candidates(call, spans)
    if any(candidate["returned"] for candidate in matches):
        return "retrieved"
    if any(candidate["survived_cut"] for candidate in matches):
        return "dropped by dedup"
    return "ranking miss" if matches else "recall miss"


def whole_files(spans):
    """`spans` with each widened to its whole file, to count at file level."""
    return {
        fixture: {
            location: [(path, 1, sys.maxsize) for path, _, _ in of_location]
            for location, of_location in locations.items()
        }
        for fixture, locations in spans.items()
    }


def _rag_on(calls):
    return [call for call in calls if call["rag_enabled"]]


def tally_calls(calls, spans):
    """{state: RAG-on calls}. A call's state is the best of its locations'."""
    return Counter(
        min(
            (landing_state(call, of_location) for of_location in spans[call["fixture"]].values()),
            key=possible_states(call).index,
        )
        for call in _rag_on(calls)
    )


def tally_pairs(calls, spans):
    """{state: (RAG-on call, location) pairs}."""
    return Counter(
        landing_state(call, of_location)
        for call in _rag_on(calls)
        for of_location in spans[call["fixture"]].values()
    )


def tally_locations(calls, spans):
    """By (fixture, location), in the order of `spans`: its RAG-on "calls",
    their "states" as {state: calls}, and the "best_rank" that a matching
    candidate had in any of them, or None.
    """
    rows = {}
    for fixture, locations in spans.items():
        of_fixture = [call for call in _rag_on(calls) if call["fixture"] == fixture]
        for location, of_location in locations.items():
            ranks = [
                candidate["rank"]
                for call in of_fixture
                for candidate in matching_candidates(call, of_location)
            ]
            rows[fixture, location] = {
                "calls": len(of_fixture),
                "states": Counter(landing_state(call, of_location) for call in of_fixture),
                "best_rank": min(ranks, default=None),
            }
    return rows


def recorded_sizes(calls):
    """The values of top_k that the RAG-on calls recorded, and the numbers of
    candidates, each sorted and without repeats.
    """
    records = [call["retrieval"] for call in _rag_on(calls) if call.get("retrieval")]
    return (
        sorted({record["top_k"] for record in records}),
        sorted({len(record["candidates"]) for record in records}),
    )


def _table(header, rows):
    lines = [header, ["---"] * len(header), *rows]
    return [f"| {' | '.join(str(cell) for cell in line)} |" for line in lines]


def format_arms(calls, spans, groups):
    """The format_report() of the calls of each arm, under a heading. Only that of
    all `calls` if they are from before the arms were recorded.
    """
    if not any("arm" in call for call in calls):
        return format_report(calls, spans, groups)
    return "\n\n".join(
        f"# Arm {arm}\n\n"
        + format_report([call for call in calls if call["arm"] == arm], spans, groups)
        for arm in arms_of(calls)
    )


def _describe_retrieval(calls):
    """The first line of the report of an arm that retrieves."""
    top_ks, sizes = recorded_sizes(calls)
    top_k = ", ".join(map(str, top_ks)) or "not recorded"
    candidates = "none"
    if sizes:
        candidates = str(sizes[0]) if len(sizes) == 1 else f"{sizes[0]} to {sizes[-1]}"
    return (
        f"top_k: {top_k}. Candidates recorded per call: {candidates}. "
        '"recall miss" means "not among those recorded candidates".'
    )


def format_report(calls, spans, groups):
    """The report as markdown. `groups` is {fixture: group}. It has the state
    "pinned" only if the arm of `calls` is one with pins, and the best rank only if
    it is one that retrieves.
    """
    retrieving = all(map(_retrieves, _rag_on(calls)))
    if retrieving:
        intro = _describe_retrieval(calls)
        states = STATES if any("pinned" in call for call in calls) else STATES[1:]
    else:
        intro = (
            'This arm retrieves nothing. "not pinned" means that no pin in the prompt '
            "overlaps the location."
        )
        states = PIN_STATES
    columns = [
        tally(calls, of_level)
        for of_level in (spans, whole_files(spans))
        for tally in (tally_calls, tally_pairs)
    ]
    totals = _table(
        ["State", "Calls, chunk level", "Pairs, chunk level",
         "Calls, file level", "Pairs, file level"],
        [[state, *(column[state] for column in columns)] for state in states],
    )
    by_location = tally_locations(calls, spans)
    header = ["Fixture", "Location", "Group", "RAG-on calls", *states]
    lines = [
        [fixture, location, groups[fixture], row["calls"],
         *(row["states"][state] for state in states)]
        for (fixture, location), row in by_location.items()
    ]
    if retrieving:
        header.append("best rank")
        for line, row in zip(lines, by_location.values()):
            line.append("" if row["best_rank"] is None else row["best_rank"])
    return "\n".join([
        intro,
        "",
        "## Totals",
        "",
        "A pair is one RAG-on call and one expected fix location.",
        "",
        *totals,
        "",
        "## By location, chunk level",
        "",
        *_table(header, lines),
    ])


def _spans_in(fixture, checkout):
    """{location: [(path, start_line, end_line), ...]} for the expected fix
    locations of `fixture`, with the paths in `checkout`. Raises FixtureError
    naming every location whose name is not in its file.
    """
    spans = {
        location: [
            (str(checkout / path), start, end)
            for path, start, end in fix_location_spans(location, checkout)
        ]
        for location in fixture.expected_fix_locations
    }
    missing = [location for location, found in spans.items() if not found]
    if missing:
        raise FixtureError(f"{fixture.name}: not in its source: {', '.join(missing)}")
    return spans


def _relocate(call, checkout):
    """`call` with the paths of what it retrieved, and in an arm with pins those of
    its pins and its context, moved to `checkout`.
    """
    call = relocate_retrieval(call, checkout)
    if "pinned" not in call:
        return call
    pinned = [[str(checkout / path), start, end] for path, start, end in call["pinned"]]
    context = [{**chunk, "path": str(checkout / chunk["path"])} for chunk in call["context"]]
    return {**call, "pinned": pinned, "context": context}


def load(path, fixtures_dir, checkouts_dir):
    """What format_arms() takes, for the results file at `path`: its RAG-on calls,
    with the paths that are compared (see _relocate()) in the local checkouts, the
    spans of the expected fix locations in those, and the groups.
    """
    saved = load_results(path)
    fixtures = recorded_fixtures(saved, load_fixtures(fixtures_dir))
    checkouts = {
        fixture.name: fetch_source(fixture.repo_url, fixture.pre_fix_sha, checkouts_dir)
        for fixture in fixtures
    }
    spans = {fixture.name: _spans_in(fixture, checkouts[fixture.name]) for fixture in fixtures}
    calls = [_relocate(call, checkouts[call["fixture"]]) for call in _rag_on(saved["calls"])]
    groups = {fixture.name: judge_fixture(fixture).group for fixture in fixtures}
    return calls, spans, groups


def main(argv=None, fixtures_dir=FIXTURES_DIR, checkouts_dir=CHECKOUTS_DIR):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("path", help="a results file of the real-world fixtures")
    args = parser.parse_args(argv)
    try:
        loaded = load(args.path, fixtures_dir, checkouts_dir)
    except (RejudgeError, FixtureError, FetchError) as exc:
        sys.exit(str(exc))
    print(format_arms(*loaded))


if __name__ == "__main__":
    main()
