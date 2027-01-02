"""Tests for the comparison of arms on the real-world set: which calls are judged
against each other, on what source and in which position, and how the results are
counted and printed (evals/real_world/arms.py, judging.py and run.py).

No network and no model: the source is made up and the judge is a mock.
"""
import contextlib
import io
import json
import random
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from evals.real_world import run as run_module
from evals.real_world.arms import DEFAULT_ARMS, Comparison, arms_of, comparisons
from evals.real_world.frames import map_frames
from evals.real_world.judging import (
    describe_arms,
    judge_comparisons,
    judge_segments,
    pair_contexts,
    tally,
    tally_comparisons,
    tally_retrieval,
)
from tests._eval_real_world_e2e_runner import judge_reply
from tests.test_eval_real_world import FIXTURE, TRACEBACK
from tests.test_eval_real_world_judging import JudgingTestCase

DATA_DIR = Path(__file__).resolve().parent / "data"

# What the summary calls the two sides of the default comparison.
RAG_SIDES = r"(?i)rag.(on|off)\b"


def call(arm, run_index=0, fixture=FIXTURE["name"], **changes):
    record = {
        "fixture": fixture, "arm": arm, "rag_enabled": arm != "off", "run_index": run_index,
        "explanation": f"By {arm} in run {run_index}.", "generation_failed": False,
        "traceback": TRACEBACK, "latency_seconds": 1.0, "prompt_tokens": 100,
        "completion_tokens": 20,
    }
    if arm != "off":
        chunk = {"path": f"src/shop/{arm}.py", "start_line": 1, "end_line": 2, "text": f"# {arm}"}
        retrieval = None if arm in ("b1", "b2") else {"top_k": 1, "candidates": []}
        record.update(retrieval=retrieval, context=[chunk])
    return {**record, **changes}


class ArmsTest(unittest.TestCase):

    def test_the_first_is_the_baseline(self):
        self.assertEqual(comparisons(["off", "a"]), [("a", "off")])
        self.assertEqual(comparisons(["a", "c1", "c2"]), [("c1", "a"), ("c2", "a")])
        self.assertEqual(comparisons(["a", "b1", "b2"]), [("b1", "a"), ("b2", "a")])
        self.assertEqual(comparisons(["a"]), [])
        self.assertEqual(comparisons([]), [])

    def test_a_twin_without_retrieval_against_the_arm_with_it(self):
        [comparison] = comparisons(["c1", "b1"])
        self.assertEqual((comparison.candidate, comparison.baseline), ("b1", "c1"))
        self.assertEqual(comparison.key, "b1_vs_c1")

    def test_the_arms_of_a_file(self):
        calls = [call(arm, fixture=fixture) for fixture in "fg" for arm in ("c2", "off", "a")]
        self.assertEqual(arms_of(calls), ("c2", "off", "a"))
        for record in calls:
            del record["arm"]
        self.assertEqual(arms_of(calls), DEFAULT_ARMS)


class JudgeComparisonsTest(JudgingTestCase):

    ARMS = ("a", "c1", "c2")

    def judge(self, arms, calls, fixtures=None, settled=None, seed=7):
        """The judgments by comparison, and the prompts that led to them."""
        client = MagicMock()
        client.chat.completions.create.side_effect = lambda **kwargs: MagicMock(
            choices=[MagicMock(message=MagicMock(content=judge_reply()), finish_reason="stop")],
            usage=MagicMock(prompt_tokens=200, completion_tokens=80),
        )
        fixtures = fixtures or [self.fixture()]
        segments = {
            fixture.name: judge_segments(fixture, self.checkout, map_frames(fixture, self.checkout))
            for fixture in fixtures
        }
        compared = {
            comparison: (
                comparison.calls_in(calls), settled or {}, pair_contexts(comparison.calls_in(calls))
            )
            for comparison in comparisons(arms)
        }
        with patch("evals.judge.get_judge_client", return_value=client), patch(
            "evals.judge.get_judge_model", return_value="m"
        ):
            judged = judge_comparisons(fixtures, compared, segments, 1, seed)
        return judged, [
            sent.kwargs["messages"][0]["content"]
            for sent in client.chat.completions.create.call_args_list
        ]

    def test_each_arm_is_judged_against_the_baseline(self):
        calls = [call(arm, run_index) for arm in self.ARMS for run_index in (0, 1)]
        judged, prompts = self.judge(self.ARMS, calls)
        self.assertEqual(list(judged), [("c1", "a"), ("c2", "a")])
        judgments = [judgment for judgments in judged.values() for judgment in judgments]
        self.assertEqual(
            [(j["candidate"], j["baseline"], j["run_index"]) for j in judgments],
            [("c1", "a", 0), ("c1", "a", 1), ("c2", "a", 0), ("c2", "a", 1)],
        )
        for judgment, prompt in zip(judgments, prompts):
            candidate, run_index = judgment["candidate"], judgment["run_index"]
            sides = [f"By {arm} in run {run_index}." for arm in (candidate, "a")]
            if not judgment["rag_on_is_a"]:
                sides.reverse()
            self.assertIn("## Explanation A\n\n{}\n\n## Explanation B\n\n{}\n".format(*sides), prompt)
            # The judge prefers A.
            self.assertEqual(
                judgment["winner_side"], "rag_on" if judgment["rag_on_is_a"] else "rag_off"
            )
            # The source has the context of these two calls and no other.
            self.assertEqual(
                judgment["source_added"],
                [["src/shop/a.py", 1, 2], [f"src/shop/{candidate}.py", 1, 2]],
            )
            self.assertEqual(
                [f"### src/shop/{arm}.py:1-2\n" in prompt for arm in self.ARMS],
                [True, candidate == "c1", candidate == "c2"],
            )

    def test_the_overlap_is_that_of_the_candidates_retrieval(self):
        def retrieved(start):
            path = str(self.checkout / "src/shop/views.py")
            chunk = {"file_path": path, "start_line": start, "end_line": start, "returned": True}
            return {"top_k": 1, "candidates": [chunk]}

        # The pin has the fix, which does not count.
        pin = {"pinned": [["src/shop/views.py", 1, 3]]}
        judged, _ = self.judge(self.ARMS, [
            call("a", retrieval=retrieved(1)),
            call("c1", retrieval=retrieved(9), **pin),
            call("c2", retrieval=retrieved(3), **pin),
        ])
        self.assertEqual(
            [judgment["overlap"] for [judgment] in judged.values()], ["no_overlap", "overlap"]
        )

    def test_an_arm_that_does_not_retrieve(self):
        """Judged like any other, here against the arm that retrieves as well."""
        judged, [prompt] = self.judge(("c1", "b1"), [call("c1"), call("b1")])
        [(comparison, [judgment])] = judged.items()
        self.assertEqual(comparison.key, "b1_vs_c1")
        self.assertEqual((judgment["candidate"], judgment["baseline"]), ("b1", "c1"))
        # The shared source has the context of both calls.
        self.assertEqual(
            judgment["source_added"], [["src/shop/b1.py", 1, 2], ["src/shop/c1.py", 1, 2]]
        )
        for arm in ("b1", "c1"):
            self.assertIn(f"### src/shop/{arm}.py:1-2\n```\n# {arm}\n```", prompt)
        # The candidate has no retrieval that could overlap with the source.
        self.assertEqual(judgment["overlap"], "unknown")

    def test_the_order_of_the_draws(self):
        """By comparison, then by fixture, then by run."""
        fixtures = [self.fixture(name=name) for name in ("one", "two")]
        calls = [
            call(arm, run_index, name)
            for name in ("one", "two") for arm in self.ARMS for run_index in (0, 1, 2)
        ]
        rng = random.Random(7)
        draws = [rng.random() < 0.5 for _ in range(12)]
        self.assertNotEqual(draws[:6], draws[6:])
        judged, _ = self.judge(self.ARMS, calls, fixtures)
        self.assertEqual(
            [j["rag_on_is_a"] for judgments in judged.values() for j in judgments], draws
        )
        # So another arm at the end changes nothing for those before it.
        judged, _ = self.judge(self.ARMS[:2], calls, fixtures)
        self.assertEqual([j["rag_on_is_a"] for j in judged["c1", "a"]], draws[:6])

    def test_the_draws_of_the_default_arms(self):
        calls = [call(arm, run_index) for arm in DEFAULT_ARMS for run_index in range(5)]
        judged, _ = self.judge(DEFAULT_ARMS, calls)
        # Stored values, so that this also fails if the way to draw changes.
        self.assertEqual(
            [j["rag_on_is_a"] for j in judged["a", "off"]], [True, True, False, True, False]
        )

    def test_nothing_is_drawn_for_a_settled_position(self):
        calls = [call(arm, run_index) for arm in DEFAULT_ARMS for run_index in range(3)]
        judged, _ = self.judge(DEFAULT_ARMS, calls, settled={(FIXTURE["name"], 0): False})
        self.assertEqual(
            [j["rag_on_is_a"] for j in judged["a", "off"]], [False, True, True]
        )

    def test_the_tallies(self):
        calls = [call(arm, run_index) for arm in self.ARMS for run_index in (0, 1)]
        calls[1].update(retrieval=None)
        calls[2].update(explanation=None, generation_failed=True)
        judged, _ = self.judge(self.ARMS, calls)
        self.assertEqual(judged["c1", "a"][0]["generation_failed_sides"], ["rag_on"])
        tallies = tally_comparisons(judged, calls)
        self.assertEqual(list(tallies), ["c1_vs_a", "c2_vs_a"])
        for key, skipped, failures in (("c1_vs_a", 1, 1), ("c2_vs_a", 0, 0)):
            with self.subTest(key):
                self.assertEqual(sum(tallies[key]["wins_by_group"]["overall"].values()), 2 - skipped)
                self.assertEqual(tallies[key]["skipped_pairs"], skipped)
                self.assertEqual(tallies[key]["generation"], {"failures": failures, "calls": 4})
                # Of both arms.
                self.assertEqual(tallies[key]["retrieval"], {"failures": 1, "calls": 4})
        # One comparison has them as ever.
        judged, _ = self.judge(self.ARMS[:2], calls)
        [judgments] = judged.values()
        self.assertEqual(tally_comparisons(judged, calls), tally(judgments, calls[:4]))


class RetrievalFailuresTest(unittest.TestCase):
    """Only a call that was to retrieve can fail to."""

    CALLS = [call("a"), call("c1", 0), call("c1", 1, retrieval=None), call("b1", 0), call("b1", 1)]

    def test_the_counts(self):
        self.assertEqual(tally_retrieval(self.CALLS), {"failures": 1, "calls": 3})
        for arms, failures, calls in (
            (("a", "b1"), 0, 1), (("c1", "b1"), 1, 2), (("b1", "b2"), 0, 0)
        ):
            [comparison] = comparisons(arms)
            with self.subTest(comparison.key):
                self.assertEqual(
                    tally([], comparison.calls_in(self.CALLS))["retrieval"],
                    {"failures": failures, "calls": calls},
                )

    def test_the_lines_that_are_printed(self):
        rest = "median latency 1.00s, mean prompt tokens 100, mean completion tokens 20"
        self.assertEqual(list(describe_arms(self.CALLS)), [
            f"a: 1 calls, 0 generation failures, 0 retrieval failures, {rest}",
            f"c1: 2 calls, 0 generation failures, 1 retrieval failures, {rest}",
            f"b1: 2 calls, 0 generation failures, {rest}",
        ])


class DescribeArmsTest(unittest.TestCase):

    def test_a_line_per_arm(self):
        failed = {"explanation": None, "generation_failed": True}
        nothing = {"prompt_tokens": None, "completion_tokens": None}
        self.assertEqual(
            list(describe_arms([
                call("off", 0, latency_seconds=1, **failed, **nothing),
                call("off", 1, latency_seconds=2, **nothing),
                call("off", 2, latency_seconds=9, **nothing),
                call("c1", 0, latency_seconds=2, prompt_tokens=100, completion_tokens=10),
                call("c1", 1, latency_seconds=3, prompt_tokens=301, completion_tokens=20),
                call("c1", 2, latency_seconds=30, retrieval=None, **nothing),
            ])),
            [
                "off: 3 calls, 1 generation failures, median latency 2.00s, "
                "mean prompt tokens not captured, mean completion tokens not captured",
                "c1: 3 calls, 0 generation failures, 1 retrieval failures, median latency 3.00s, "
                "mean prompt tokens 200, mean completion tokens 15",
            ],
        )


class PrintResultsTest(unittest.TestCase):
    maxDiff = None

    def printed(self, results):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            run_module._print_results(results)
        return output.getvalue()

    def stored(self):
        """A results file from before the arms were recorded."""
        path = DATA_DIR / "eval_real_world_results.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_the_default_output_is_what_it_was(self):
        """Compared with what the harness printed before there were arms."""
        expected = (DATA_DIR / "eval_real_world_stdout.txt").read_text(encoding="utf-8")
        results = self.stored()
        self.assertEqual(self.printed(results), expected)
        for record in results["calls"]:
            record["arm"] = "a" if record["rag_enabled"] else "off"
        for judgment in results["judgments"]:
            judgment.update(candidate="a", baseline="off")
        self.assertEqual(self.printed(results), expected)

    def with_arms(self, *arms):
        """The stored results as if they were of these arms: the calls of the first
        are the stored ones without RAG, those of each other are the ones with it.
        """
        results = self.stored()
        off, on = (
            [record for record in results["calls"] if record["rag_enabled"] == with_rag]
            for with_rag in (False, True)
        )
        results["calls"] = [
            {**record, "arm": arm, "rag_enabled": arm != "off", "retrieval": {"candidates": []}}
            for arm in arms for record in (off if arm == arms[0] else on)
        ]
        judged = {
            comparison: [{**judgment, **comparison._asdict()} for judgment in results["judgments"]]
            for comparison in comparisons(arms)
        }
        results.update(run_module._judged_results(judged, results["calls"]))
        return results

    def test_one_summary_per_comparison(self):
        results = self.with_arms("a", "c1", "c2")
        # So that the two are not the same.
        for judgment in Comparison("c2", "a").judgments_in(results["judgments"]):
            judgment.update(judge_failure=False, judgment_skipped=True)
        judged = {
            one: one.judgments_in(results["judgments"]) for one in comparisons(["a", "c1", "c2"])
        }
        results.update(run_module._judged_results(judged, results["calls"]))
        before, first, second = self.printed(results).split("\n== Arm ")
        self.assertNotRegex(before + first + second, RAG_SIDES)
        for arm in ("a", "c1", "c2"):
            self.assertIn(f"\n  {arm}: 4 calls, 0 generation failures, 0 retrieval failures, ", before)
        # For the whole run. It is the first such line, which the workflow shows.
        self.assertIn("\nJUDGE FAILURES: 1 of 4 comparisons", before)

        self.assertTrue(first.startswith("c1 against arm a, the baseline ==\nJUDGE FAILURES: 1 of 4"))
        for line in (
            "fixtures: 2   calls: 8   judgments: 4\n",
            "  Group overall: arm c1 3, arm a 0, tie 0  (of 3)\n",
            "    fix_would_work           c1=3    a=0\n",
            "  Group overall: c1=6    a=3\n",
            "overlap: comparisons=2 wins c1=2 a=0 tie=0; no_fabrication yes c1=2 a=0; ",
            "  a: mean 4.00s, p50 4.00s (n=4)\n  c1: mean 6.00s, p50 6.00s (n=4)\n",
            "    a: prompt=40 completion=20 (~$0.0000)\n    c1: prompt=40",
        ):
            self.assertIn(line, first)
        self.assertNotIn("c2", first)

        self.assertTrue(second.startswith("c2 against arm a, the baseline ==\n\ngenerator: "))
        self.assertIn("RUN INCOMPLETE: all 4 pair(s) were skipped", second)
        self.assertNotIn("c1", second)
        # The times are those of the run.
        self.assertNotIn("Wall-clock", first)
        self.assertEqual(second.count("Wall-clock"), 1)
        self.assertIn("  judge: 34.5s (concurrency 1, 0 retries)\n", second)

    def test_one_comparison_that_is_not_the_default(self):
        output = self.printed(self.with_arms("off", "c1"))
        self.assertNotRegex(output, RAG_SIDES)
        self.assertIn("== Arm c1 against arm off, the baseline ==\nJUDGE FAILURES: 1 of 4", output)
        self.assertEqual(output.count("JUDGE FAILURES"), 1)
        self.assertIn("  Group overall: arm c1 3, arm off 0, tie 0  (of 3)\n", output)

    def test_without_a_judge(self):
        results = self.with_arms("a", "c1")
        del results["judgments"]
        output = self.printed(results)
        self.assertNotRegex(output, RAG_SIDES)
        self.assertTrue(output.endswith("mean completion tokens 5\nNothing was judged.\n"))


if __name__ == "__main__":
    unittest.main()
