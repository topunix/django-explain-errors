"""What --rejudge needs apart from judging: reading a saved results file, making
sure that its pairs can still be judged as they were, and putting the new
judgments in with the old ones. It explains nothing and calls no model.

What a new judgment keeps of the old one is in "Judging a saved file again" in
evals/README.md.
"""
import json
from pathlib import Path

from evals.real_world.arms import arms_of, comparisons


class RejudgeError(Exception):
    """The file cannot be judged again."""


def load_results(path):
    """The contents of a real-world results file."""
    try:
        results = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RejudgeError(f"cannot read {path}: {exc}") from exc
    if not isinstance(results, dict) or results.get("fixture_set") != "real_world":
        raise RejudgeError(f"{path} is not a results file of the real-world fixtures")
    return results


def saved_comparisons(saved):
    """{Comparison: the "calls" and the "judgments" of it in `saved`}. The functions
    below that take a results file as `saved`, and go by pairs, take one of these.
    """
    return {
        comparison: {
            "calls": comparison.calls_in(saved["calls"]),
            "judgments": comparison.judgments_in(saved.get("judgments", [])),
        }
        for comparison in comparisons(arms_of(saved["calls"]))
    }


def pair_of(record):
    """What a judgment and the two calls it compares have in common, within one
    comparison of arms.
    """
    return record["fixture"], record["run_index"]


def pairs_to_judge(saved, everything):
    """The pairs of calls in `saved` that have no judgment or a failed one, or,
    if `everything`, all but those that were skipped for want of an explanation.
    """
    judgments = {pair_of(judgment): judgment for judgment in saved.get("judgments", [])}

    def is_wanted(pair):
        judgment = judgments.get(pair)
        if judgment is None:
            return True
        return not judgment.get("judgment_skipped") and (everything or judgment["judge_failure"])

    return {pair for pair in map(pair_of, saved["calls"]) if is_wanted(pair)}


def recorded_positions(saved):
    """{pair: whether RAG-on was explanation A} for the pairs that have a judgment."""
    return {pair_of(judgment): judgment["rag_on_is_a"] for judgment in saved.get("judgments", [])}


def recorded_fixtures(saved, fixtures):
    """Those of `fixtures` that `saved` has calls of. Raises RejudgeError if one
    is gone, or is at another commit now.
    """
    current = {fixture.name: fixture for fixture in fixtures}
    for name, record in saved["fixtures"].items():
        if name not in current:
            raise RejudgeError(f"{name}: there is no such fixture any more")
        if record["commit"] != current[name].pre_fix_sha:
            raise RejudgeError(
                f"{name}: explained at commit {record['commit']}, "
                f"but the fixture is at {current[name].pre_fix_sha} now"
            )
    return [fixture for fixture in fixtures if fixture.name in saved["fixtures"]]


def check_judge_model(saved, model):
    """Raise RejudgeError if the judgments that are kept are another judge's."""
    recorded = saved.get("judge_model", model)
    if recorded != model:
        raise RejudgeError(
            f"the file was judged by {recorded}, but EVAL_JUDGE_MODEL is {model}. One tally "
            "cannot mix judges: use the same one, or judge every pair with --rejudge-all"
        )


def check_judge_sources(saved, judge_sources):
    """Raise RejudgeError if the judge would be shown another source than before.
    Both are as judge_sources_record() returns them.
    """
    recorded = saved.get("judge_sources")
    if recorded is None:
        return
    changed = [
        name for name, source in judge_sources.items()
        if recorded.get(name, {}).get("sha256") != source["sha256"]
    ]
    if changed:
        raise RejudgeError(
            f"{', '.join(changed)}: the source for the judge is not what it was when "
            "the file was judged"
        )


def relocate_retrieval(call, checkout):
    """`call` with the paths of the chunks it retrieved, which are those of the
    machine that explained it, changed to the same files in `checkout`.

    The directory of a checkout is named after the repository and the commit, so
    what follows that name in a path is the same file on any machine. If a path
    does not have it, the call comes back without its retrieval: its overlap with
    the judge's source is then "unknown" and not a wrong "no_overlap".
    """
    retrieval = call.get("retrieval")
    if not retrieval:
        return call
    candidates = []
    for candidate in retrieval["candidates"]:
        _, name, path = candidate["file_path"].partition(f"/{checkout.name}/")
        if not name:
            return {**call, "retrieval": None}
        candidates.append({**candidate, "file_path": str(checkout / path)})
    return {**call, "retrieval": {**retrieval, "candidates": candidates}}


def merge_judgments(saved, judgments):
    """The judgments in `saved`, unchanged and in their order, with those of
    `judgments` in place of the ones for the same pairs.
    """
    merged = {pair_of(judgment): judgment for judgment in saved.get("judgments", [])}
    for judgment in judgments:
        pair = pair_of(judgment)
        # What the generator retrieved and what the judge is shown are the same.
        overlap = merged.get(pair, {}).get("overlap", judgment["overlap"])
        merged[pair] = {**judgment, "overlap": overlap}
        if not judgment.get("judgment_skipped"):
            merged[pair]["rejudged"] = True
    return list(merged.values())
