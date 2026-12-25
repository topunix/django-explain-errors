"""The synthetic harness's output, compared byte for byte with a stored copy.

evals/real_world/ reuses the tallies and the summary in evals/run.py. This
fails if changing them for its sake changes what a synthetic run prints or
writes. The stored copy in tests/data/ was made before they were first reused.
After an intended change to the synthetic output, make it again with

    DJANGO_SETTINGS_MODULE=test_settings python -m tests.test_eval_synthetic_output
"""
import contextlib
import io
import itertools
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from evals import run
from evals.judge import QUESTION_KEYS

DATA_DIR = Path(__file__).resolve().parent / "data"
RESULTS_FILE = DATA_DIR / "eval_synthetic_results.json"
STDOUT_FILE = DATA_DIR / "eval_synthetic_stdout.txt"

# Two fixtures of group A, one of group B.
FIXTURES = ("none_attribute", "bad_lookup", "template_typo")

# By fixture and run: who the judge prefers, or what goes wrong.
OUTCOMES = {
    ("none_attribute", 0): "rag_on",
    ("none_attribute", 1): "generation failure",
    ("bad_lookup", 0): "rag_off",
    ("bad_lookup", 1): "judge failure",
    ("template_typo", 0): "tie",
    ("template_typo", 1): "rag_on",
}

SEGMENTS = {
    name: [run.JudgeSegment(f"blog/{name}.py (f)", "def f():\n    pass", ((f"/app/{name}.py", 1, 2),))]
    for name in FIXTURES
}


def _calls():
    for rag_enabled in (False, True):
        for (name, run_index), outcome in OUTCOMES.items():
            failed = rag_enabled and outcome == "generation failure"
            call = {
                "fixture": name,
                "group": _group(name),
                "rag_enabled": rag_enabled,
                "run_index": run_index,
                "explanation": None if failed else f"{name} {run_index}",
                "traceback": "Traceback",
                "latency_seconds": 1.5 + run_index + rag_enabled,
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "status_code": 500,
                "generation_failed": failed,
                "generation_error": "no luck" if failed else None,
            }
            if rag_enabled:
                call["retrieval"] = _retrieval(name, run_index)
            yield call


def _group(name):
    from evals.fixtures import FIXTURES_BY_NAME

    return FIXTURES_BY_NAME[name].group


def _retrieval(name, run_index):
    """Overlaps with the judge's source, except for bad_lookup. The last call has
    none."""
    if (name, run_index) == ("template_typo", 1):
        return None
    start = 50 if name == "bad_lookup" else 2
    chunk = {"file_path": f"/app/{name}.py", "start_line": start, "end_line": start + 9}
    return {"top_k": 1, "candidates": [
        {**chunk, "rank": 1, "survived_cut": True, "returned": True},
    ]}


def _compare(client, model, traceback, fixture, source, off, on, rag_on_is_a):
    """Stands in for evals.judge.compare. The explanation says which run it is."""
    outcome = OUTCOMES[fixture.name, int(off.split()[1])]
    record = {
        "fixture": fixture.name,
        "group": fixture.group,
        "judge_failure": outcome == "judge failure",
        "error": None,
        "rag_on_is_a": rag_on_is_a,
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "retries": 1,
    }
    if outcome == "judge failure":
        return {**record, "error": "not JSON", "winner_side": None, "a": None, "b": None}
    claims = [{"claim": "f is in the app", "status": "verified"}]
    on_answers = {"claims": claims * 2, **dict.fromkeys(QUESTION_KEYS, True)}
    off_answers = {"claims": claims, **dict.fromkeys(QUESTION_KEYS, False), "identifies_cause": True}
    a, b = (on_answers, off_answers) if rag_on_is_a else (off_answers, on_answers)
    return {**record, "winner_side": outcome, "a": a, "b": b}


def synthetic_run():
    """What run.main() prints and the bytes it writes, given fixed calls, verdicts
    and clocks."""
    clock = itertools.count()
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    stdout = io.StringIO()
    options = ["--runs", "2", "--seed", "7", "--judge-concurrency", "1"]
    for name in FIXTURES:
        options += ["--fixture", name]
    with tempfile.TemporaryDirectory() as tmp, patch.multiple(
        run,
        RESULTS_DIR=Path(tmp),
        FIXTURE_APP_DIR=Path("/app"),
        _setup_django=lambda: None,
        _reset_database=lambda: None,
        _build_rag_index=lambda: {"chunks_embedded": 3, "files_scanned": 2},
        _git_sha=lambda: "a" * 40,
        run_all=lambda fixtures, runs: (list(_calls()), {}),
        build_judge_segments=lambda fixtures, exceptions: SEGMENTS,
        time=SimpleNamespace(perf_counter=lambda: float(next(clock))),
        datetime=SimpleNamespace(
            datetime=SimpleNamespace(now=lambda tz: now), timezone=timezone
        ),
    ), patch("evals.judge.compare", _compare), patch.dict(
        os.environ, {"EVAL_JUDGE_API_KEY": "test-key", "EVAL_JUDGE_MODEL": "anthropic/claude-sonnet-5"}
    ), contextlib.redirect_stdout(stdout):
        path = run.main(options)
        results = path.read_bytes()
        return stdout.getvalue().replace(str(path), path.name), results


class SyntheticOutputTest(unittest.TestCase):
    maxDiff = None

    def test_it_is_what_it_was(self):
        stdout, results = synthetic_run()
        self.assertEqual(stdout, STDOUT_FILE.read_text(encoding="utf-8"))
        self.assertEqual(results.decode("utf-8"), RESULTS_FILE.read_text(encoding="utf-8"))


if __name__ == "__main__":
    new_stdout, new_results = synthetic_run()
    STDOUT_FILE.write_text(new_stdout, encoding="utf-8")
    RESULTS_FILE.write_bytes(new_results)
