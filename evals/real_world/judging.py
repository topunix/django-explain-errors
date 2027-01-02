"""What the judge is given about a real-world fixture, and the tallies of its
verdicts.

The comparison itself, the draw of positions and the counting are those of the
synthetic harness. What the judge sees and does not see is described in
"Real-world fixtures" in evals/METHODOLOGY.md.
"""
import ast
import random
import statistics
from collections import defaultdict, namedtuple
from itertools import chain
from operator import itemgetter

from evals.judge import format_source_section
from evals.real_world.arms import RETRIEVING_ARMS, arm_of, arms_of
from evals.real_world.audit import definitions_named, fix_line_finder
from evals.real_world.frames import innermost_frame
from evals.real_world.rejudge import pair_of
from evals.run import (
    JudgeSegment,
    _source_texts_from_segments,
    judge_all,
    tag_overlap,
    tally_generation,
    tally_in_flight_retries,
    tally_judgments,
    tally_overlap_split,
    tally_retries,
)
from explain_errors.sanitize import sanitize_traceback

# How the summary labels each group.
GROUP_LABELS = {
    "fix_in_traceback": "fix_in_traceback -- the traceback names a file the fix is in",
    "fix_outside_traceback": "fix_outside_traceback -- it names none of them",
}
OVERALL = "overall"

# The most of one segment that the judge is shown: as much as the longest chunk
# that RAG can retrieve. A fixture rarely has more than three segments, which is
# 8,000 tokens at most.
MAX_SEGMENT_CHARS = 8000
CUT_MARKER = "... (cut here: the rest of this segment is not shown)"

# How the package ends the text of a chunk that did not fit in the prompt whole.
PACKAGE_CUT_NOTE = "\n...(truncated)..."

# Lines shown on each side of the innermost project frame's line where it is not
# in a function, such as at the top level of a module.
FRAME_CONTEXT_LINES = 10

# The fixture as evals.judge.compare() takes it.
JudgeFixture = namedtuple(
    "JudgeFixture", ["name", "group", "expected_cause", "expected_fix_location"]
)


class JudgeSourceError(Exception):
    """The judge, or the generator, would be shown a line of the fix."""


def judge_fixture(fixture):
    return JudgeFixture(
        fixture.name,
        "fix_in_traceback" if fixture.fix_in_traceback else "fix_outside_traceback",
        fixture.expected_cause,
        " and ".join(fixture.expected_fix_locations),
    )


def judge_segments(fixture, checkout, mapped):
    """The JudgeSegments for a fixture that passed the audit: the source of each
    expected fix location, and of the function that the innermost project frame
    is in. One that lies within another is left out, unless the other is cut.

    Raises JudgeSourceError if they, or the expected cause, have a line that the
    fix adds. The audit does not see to that: it reads what is indexed, and a fix
    location or a frame can be in a file that is not.
    """
    spans = chain(
        *(fix_location_spans(location, checkout) for location in fixture.expected_fix_locations),
        _innermost_frame_span(mapped, checkout),
    )
    texts = {span: _source(checkout, *span) for span in spans}
    whole = [span for span, text in texts.items() if len(text) <= MAX_SEGMENT_CHARS]
    segments = [
        JudgeSegment(f"{path}:{start}-{end}", _cut(text), ((str(checkout / path), start, end),))
        for (path, start, end), text in texts.items()
        if not any(_lies_within((path, start, end), other) for other in whole)
    ]
    check_no_fix_lines(
        fixture, [fixture.expected_cause, *(segment.content for segment in segments)],
        "LEAK to the judge",
    )
    return segments


def fix_location_spans(location, checkout):
    """Yield (path, start, end) for each function or class that an expected fix
    location names, or for the whole file if it names none. The path is relative
    to the checkout.
    """
    path, _, name = location.partition(":")
    if name:
        for node in definitions_named(checkout / path, name):
            yield (path, *_node_lines(node))
    else:
        yield path, 1, len(_lines(checkout / path))


def _innermost_frame_span(mapped, checkout):
    """Yield (path, start, end) for the function around the innermost project
    frame's line, or for the lines around it if it is in no function. Nothing if
    no frame is in the project, or the traceback has no usable line number.
    """
    innermost = innermost_frame(mapped)
    if innermost is None:
        return
    path, line = innermost.path, innermost.frame.line
    function = _function_at(checkout / path, line)
    last = len(_lines(checkout / path))
    if function:
        yield (path, *_node_lines(function))
    elif 1 <= line <= last:
        yield path, max(line - FRAME_CONTEXT_LINES, 1), min(line + FRAME_CONTEXT_LINES, last)


def _function_at(path, line):
    """The syntax tree node of the innermost function that has `line` in it, or
    None. Also None for a file that is not Python, or not of this version.
    """
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return None
    around = [
        node for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.lineno <= line <= node.end_lineno
    ]
    return max(around, key=lambda node: node.lineno, default=None)


def _node_lines(node):
    """The first and last line of a function or class, with its decorators."""
    first = min([node.lineno, *(decorator.lineno for decorator in node.decorator_list)])
    return first, node.end_lineno


def _lines(path):
    text = path.read_text(encoding="utf-8", errors="ignore")
    return text.rstrip("\n").split("\n")


def _source(checkout, path, start, end):
    """These lines, redacted as everything that is sent to an API has to be."""
    return sanitize_traceback(
        "\n".join(_lines(checkout / path)[start - 1:end]), preserve_lines=True
    )


def _cut(text):
    """`text`, cut at the last line break within MAX_SEGMENT_CHARS if it is longer."""
    if len(text) <= MAX_SEGMENT_CHARS:
        return text
    head = text[:MAX_SEGMENT_CHARS + 1].rpartition("\n")[0] or text[:MAX_SEGMENT_CHARS]
    return f"{head}\n{CUT_MARKER}"


def _lies_within(span, other):
    path, start, end = span
    other_path, other_start, other_end = other
    return span != other and path == other_path and other_start <= start and end <= other_end


def check_no_fix_lines(fixture, texts, finding):
    """Raise JudgeSourceError if one of `texts` has a line that the fix adds, by the
    audit's rules. `finding` says in the message what is wrong then.
    """
    find_fix_lines = fix_line_finder(fixture)
    shown = "\n".join(texts)
    found = {fix_line for line in shown.split("\n") for fix_line in find_fix_lines(line)}
    leaks = sorted(found.difference(fixture.realistic_lines))
    if leaks:
        raise JudgeSourceError(
            "\n".join(f"{fixture.name}: {finding}: {leak}" for leak in leaks)
        )


def pair_contexts(calls):
    """{pair: the chunks in the prompts of its two calls}, by pair_of(). None if
    any RAG-on call has no "context", as in a file from before it was recorded: the
    pairs of one file are all judged with it or all without.
    """
    if any(call["rag_enabled"] and "context" not in call for call in calls):
        return None
    contexts = defaultdict(list)
    for call in calls:
        contexts[pair_of(call)] += call.get("context", [])
    return dict(contexts)


def comparison_source(segments, chunks):
    """The source text for one comparison: the fixture's `segments` and the
    `chunks` that either prompt carried, in the order of path and line. Nothing in
    it depends on which call a chunk is from. Also returns the [path, start, end]
    of each chunk in it.
    """
    fixed = [(_relative_span(segment), segment.content) for segment in segments]
    whole = [span for span, content in fixed if not content.endswith(CUT_MARKER)]
    added = [
        (span, _with_cut_marker(text))
        for span, text in _distinct(chunks)
        if not any(span == other or _lies_within(span, other) for other in whole)
    ]
    shown = sorted(fixed + added, key=itemgetter(0))
    text = format_source_section(
        [(f"{path}:{start}-{end}", content) for (path, start, end), content in shown]
    )
    return text, [list(span) for span, _ in added]


def _relative_span(segment):
    """(path, start, end) of a segment, its path relative to the checkout."""
    [(_, start, end)] = segment.spans
    return segment.label.rpartition(":")[0], start, end


def _distinct(chunks):
    """The (span, text) of each of `chunks`, once and in order. Of one that was
    cut in one prompt, only the longest text.
    """
    texts_by_span = defaultdict(set)
    for chunk in chunks:
        span = chunk["path"], chunk["start_line"], chunk["end_line"]
        texts_by_span[span].add(chunk["text"])
    return [
        (span, text)
        for span, texts in sorted(texts_by_span.items())
        for text in sorted(texts)
        if not _is_shorter_copy(text, texts)
    ]


def _is_shorter_copy(text, texts):
    """Whether `text` was cut, and another of `texts`, which have the same span,
    has more of it. One that does not is another piece of the same long line.
    """
    body = text.removesuffix(PACKAGE_CUT_NOTE)
    return body != text and any(other != text and other.startswith(body) for other in texts)


def _with_cut_marker(text):
    body = text.removesuffix(PACKAGE_CUT_NOTE)
    return text if body == text else f"{body}\n{CUT_MARKER}"


def judge_calls(
    fixtures, calls, segments_by_fixture, concurrency, seed, positions=None, contexts=None
):
    """Compare the two explanations of each pair in `calls`. Returns the source
    text of each fixture's own segments, and the judgments, tagged by overlap with
    those. `positions` are as for judge_all(). `contexts`, as pair_contexts()
    returns them, are shown to the judge too, and each judgment has what that
    added as "source_added".
    """
    source_texts = _source_texts_from_segments(segments_by_fixture)
    sources = {
        pair: comparison_source(segments_by_fixture[pair[0]], chunks)
        for pair, chunks in (contexts or {}).items()
    }
    judgments = judge_all(
        [judge_fixture(fixture) for fixture in fixtures], calls, {},
        concurrency=concurrency, seed=seed, source_texts=source_texts, positions=positions,
        comparison_texts={pair: text for pair, (text, _) in sources.items()},
    )
    added = {pair: spans for pair, (_, spans) in sources.items()}
    for judgment in judgments:
        judgment["source_added"] = added.get(pair_of(judgment), [])
    return source_texts, tag_overlap(judgments, calls, segments_by_fixture)


# What there is to judge of a comparison: its calls, and the other two as for
# judge_calls().
ToJudge = namedtuple("ToJudge", ["calls", "positions", "contexts"])


def judge_comparisons(fixtures, compared, segments_by_fixture, concurrency, seed):
    """Judge several comparisons. `compared` is {Comparison: ToJudge}. Returns
    {Comparison: judgments}, each judgment with its "candidate" and "baseline".

    The positions that are not settled are drawn from one generator, by comparison
    in the order of `compared`, then by fixture, then by run.
    """
    rng = random.Random(seed)
    judged = {}
    for comparison, (calls, positions, contexts) in compared.items():
        sides = comparison.as_sides(calls)
        _, judgments = judge_calls(
            fixtures, sides, segments_by_fixture, concurrency, seed,
            draw_positions(fixtures, sides, positions, rng), contexts,
        )
        judged[comparison] = [{**judgment, **comparison._asdict()} for judgment in judgments]
    return judged


def draw_positions(fixtures, calls, settled, rng):
    """{pair: whether the candidate is explanation A} for the pairs in `calls`, in
    the order of judge_all(). Nothing is drawn for those in `settled`.
    """
    pairs = [
        (fixture.name, run_index)
        for fixture in fixtures
        for run_index in sorted({c["run_index"] for c in calls if c["fixture"] == fixture.name})
    ]
    return {pair: settled[pair] if pair in settled else rng.random() < 0.5 for pair in pairs}


def tally_comparisons(judged, calls):
    """The results file's "tallies": the tally() of the only comparison in `judged`,
    {Comparison: judgments}, or if there are several, of each by its key.
    """
    tallies = {
        comparison.key: tally(judgments, comparison.calls_in(calls))
        for comparison, judgments in judged.items()
    }
    return tallies if len(tallies) > 1 else next(iter(tallies.values()))


def tally(judgments, calls):
    """The results file's "tallies". The counts by group also have them OVERALL."""
    by_group = tally_judgments(judgments, GROUP_LABELS)
    overall = tally_judgments(
        [{**judgment, "group": OVERALL} for judgment in judgments], [OVERALL]
    )
    for key in ("wins_by_group", "question_yes_counts_by_group", "claim_counts_by_group"):
        by_group[key].update(overall[key])
    return {
        **by_group,
        "judge_retries": tally_retries(judgments),
        "judge_in_flight_retries": tally_in_flight_retries(judgments),
        "overlap_split": tally_overlap_split(judgments, GROUP_LABELS),
        "generation": tally_generation(calls),
        "retrieval": tally_retrieval(calls),
    }


def tally_retrieval(calls):
    """Count the calls where retrieval failed, out of those in arms that retrieve. The
    prompt then has only the traceback and, in an arm that pins source, the pins.
    """
    retrieving = [call for call in calls if arm_of(call) in RETRIEVING_ARMS]
    return {
        "failures": sum(call["retrieval"] is None for call in retrieving),
        "calls": len(retrieving),
    }


def describe_arms(calls):
    """Yield a line to print about the calls of each arm. The means are over the calls
    that have a token count.
    """
    for arm in arms_of(calls):
        of_arm = [call for call in calls if arm_of(call) == arm]
        failures = tally_generation(of_arm)["failures"]
        parts = [f"{len(of_arm)} calls", f"{failures} generation failures"]
        if arm in RETRIEVING_ARMS:
            parts.append(f"{tally_retrieval(of_arm)['failures']} retrieval failures")
        latency = statistics.median(call["latency_seconds"] for call in of_arm)
        parts.append(f"median latency {latency:.2f}s")
        parts += [
            f"mean {kind} tokens {_mean_tokens(of_arm, kind)}" for kind in ("prompt", "completion")
        ]
        yield f"{arm}: {', '.join(parts)}"


def _mean_tokens(calls, kind):
    """The mean of the token counts that `calls` have, as text to print."""
    counts = [call[f"{kind}_tokens"] for call in calls if call[f"{kind}_tokens"] is not None]
    return f"{statistics.mean(counts):.0f}" if counts else "not captured"
