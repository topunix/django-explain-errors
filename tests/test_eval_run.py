"""Plumbing tests for the eval harness's entry point (evals/run.py).

Fully mocked / subprocess-isolated, same as the rest of the eval harness's
plumbing tests: no real API calls anywhere in this file.
"""
import contextlib
import dataclasses
import glob
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import random
import runpy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from evals.fixtures import FIXTURES_BY_NAME
from evals.run import (
    JudgeSegment,
    _RetrievalCaptureHandler,
    _capture_call,
    _extract_setting,
    _settings_source,
    _source_texts_from_segments,
    build_judge_sources,
    comparison_overlap,
    estimate_cost_usd,
    exit_status,
    is_generation_failure,
    judge_all,
    parse_generation_error,
    print_summary,
    run_fixture,
    spans_intersect,
    tag_overlap,
    tally_generation,
    tally_in_flight_retries,
    tally_judgments,
    tally_latency,
    tally_overlap_split,
    tally_retries,
    tally_usage,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    import sqlite_vec  # noqa: F401
    HAS_SQLITE_VEC = True
except ImportError:
    HAS_SQLITE_VEC = False

requires_sqlite_vec = unittest.skipUnless(
    HAS_SQLITE_VEC, "sqlite-vec not installed (rag extra)"
)


def _judgment(group, winner_side, rag_on_is_a=True, judge_failure=False, a=None, b=None):
    return {
        "group": group,
        "judge_failure": judge_failure,
        "winner_side": winner_side,
        "rag_on_is_a": rag_on_is_a,
        "a": a
        if a is not None
        else {
            "claims": [],
            "identifies_cause": True,
            "points_to_fix_location": True,
            "fix_would_work": True,
            "written_for_learner": True,
            "no_fabrication": True,
        },
        "b": b
        if b is not None
        else {
            "claims": [],
            "identifies_cause": False,
            "points_to_fix_location": False,
            "fix_would_work": False,
            "written_for_learner": False,
            "no_fabrication": False,
        },
    }


class TallyJudgmentsTest(unittest.TestCase):

    def test_per_group_win_counts(self):
        judgments = [
            _judgment("A", "rag_on"),
            _judgment("A", "rag_on"),
            _judgment("A", "rag_off"),
            _judgment("B", "tie"),
            _judgment("B", "rag_off"),
        ]

        result = tally_judgments(judgments)

        self.assertEqual(result["wins_by_group"]["A"], {"rag_on": 2, "rag_off": 1, "tie": 0})
        self.assertEqual(result["wins_by_group"]["B"], {"rag_on": 0, "rag_off": 1, "tie": 1})

    def test_judge_failures_are_counted_and_excluded_from_wins(self):
        judgments = [
            _judgment("A", "rag_on"),
            {
                "group": "A",
                "judge_failure": True,
                "winner_side": None,
                "rag_on_is_a": True,
                "a": None,
                "b": None,
            },
        ]

        result = tally_judgments(judgments)

        self.assertEqual(result["judge_failures"], 1)
        self.assertEqual(result["wins_by_group"]["A"]["rag_on"], 1)
        self.assertEqual(sum(result["wins_by_group"]["A"].values()), 1)

    def test_question_yes_counts_follow_rag_on_off_not_raw_a_b(self):
        # rag_on_is_a=True: judge's "a" answers describe the RAG-on side.
        result = tally_judgments([_judgment("A", "rag_on", rag_on_is_a=True)])
        q = result["question_yes_counts_by_group"]["A"]
        self.assertEqual(q["rag_on"]["identifies_cause"], 1)
        self.assertEqual(q["rag_off"]["identifies_cause"], 0)
        self.assertEqual(q["rag_on"]["no_fabrication"], 1)
        self.assertEqual(q["rag_off"]["no_fabrication"], 0)

        # rag_on_is_a=False: judge's "b" answers now describe the RAG-on side.
        result = tally_judgments([_judgment("A", "rag_off", rag_on_is_a=False)])
        q = result["question_yes_counts_by_group"]["A"]
        self.assertEqual(q["rag_on"]["identifies_cause"], 0)
        self.assertEqual(q["rag_off"]["identifies_cause"], 1)

    def test_empty_list_yields_zeroed_tally(self):
        result = tally_judgments([])
        self.assertEqual(result["wins_by_group"]["A"], {"rag_on": 0, "rag_off": 0, "tie": 0})
        self.assertEqual(result["judge_failures"], 0)
        self.assertEqual(result["claim_counts_by_group"]["A"], {"rag_on": 0, "rag_off": 0})

    def test_claim_counts_follow_rag_on_off_not_raw_a_b(self):
        a = {
            "claims": [{"claim": "x", "status": "verified"}, {"claim": "y", "status": "absent"}],
            "identifies_cause": True,
            "points_to_fix_location": True,
            "fix_would_work": True,
            "written_for_learner": True,
            "no_fabrication": True,
        }
        b = {
            "claims": [{"claim": "z", "status": "verified"}],
            "identifies_cause": False,
            "points_to_fix_location": False,
            "fix_would_work": False,
            "written_for_learner": False,
            "no_fabrication": False,
        }

        # rag_on_is_a=True: a's two claims describe the RAG-on side.
        result = tally_judgments([_judgment("A", "rag_on", rag_on_is_a=True, a=a, b=b)])
        self.assertEqual(result["claim_counts_by_group"]["A"], {"rag_on": 2, "rag_off": 1})

        # rag_on_is_a=False: b's one claim now describes the RAG-on side.
        result = tally_judgments([_judgment("A", "rag_off", rag_on_is_a=False, a=a, b=b)])
        self.assertEqual(result["claim_counts_by_group"]["A"], {"rag_on": 1, "rag_off": 2})

    def test_judge_failures_do_not_count_toward_claims(self):
        judgments = [
            {
                "group": "A",
                "judge_failure": True,
                "winner_side": None,
                "rag_on_is_a": True,
                "a": None,
                "b": None,
            }
        ]
        result = tally_judgments(judgments)
        self.assertEqual(result["claim_counts_by_group"]["A"], {"rag_on": 0, "rag_off": 0})


class OtherGroupsTest(unittest.TestCase):
    """The tallies and the summary with groups that are not A and B."""

    def test_the_tallies(self):
        judgments = [_judgment("x", "rag_on"), _judgment("y", "tie")]
        tallied = tally_judgments(judgments, groups=("x", "y"))
        self.assertEqual(list(tallied["wins_by_group"]), ["x", "y"])
        self.assertEqual(tallied["wins_by_group"]["x"]["rag_on"], 1)
        self.assertEqual(tallied["wins_by_group"]["y"]["tie"], 1)
        self.assertEqual(list(tallied["claim_counts_by_group"]), ["x", "y"])
        split = tally_overlap_split([_scored("y", "overlap", "tie", True)], groups=("x", "y"))
        self.assertEqual(list(split["by_group"]), ["x", "y"])
        self.assertEqual(split["by_group"]["y"]["overlap"]["comparisons"], 1)

    def test_the_summary(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_summary(
                [], [], [_judgment("x", "rag_on")], "g", "j",
                group_labels={"x": "x -- the first", "y": "y -- the second"},
            )
        self.assertIn("  Group x -- the first: RAG-on 1, RAG-off 0, tie 0  (of 1)", out.getvalue())
        self.assertIn("  Group y no_overlap: comparisons=0", out.getvalue())
        self.assertNotIn("Group A", out.getvalue())


class TallyLatencyAndUsageTest(unittest.TestCase):

    def test_mean_and_p50_split_by_rag_enabled(self):
        calls = [
            {"rag_enabled": False, "latency_seconds": 1.0},
            {"rag_enabled": False, "latency_seconds": 3.0},
            {"rag_enabled": True, "latency_seconds": 2.0},
        ]

        result = tally_latency(calls)

        self.assertEqual(result["rag_off"]["mean_seconds"], 2.0)
        self.assertEqual(result["rag_off"]["p50_seconds"], 2.0)
        self.assertEqual(result["rag_off"]["n"], 2)
        self.assertEqual(result["rag_on"]["n"], 1)

    def test_no_calls_for_a_side_yields_none_stats(self):
        result = tally_latency([{"rag_enabled": True, "latency_seconds": 1.0}])
        self.assertIsNone(result["rag_off"]["mean_seconds"])
        self.assertEqual(result["rag_off"]["n"], 0)

    def test_usage_none_when_not_captured(self):
        calls = [{"rag_enabled": False, "prompt_tokens": None, "completion_tokens": None}]
        result = tally_usage(calls)
        self.assertIsNone(result["rag_off"]["prompt_tokens"])
        self.assertIsNone(result["rag_off"]["completion_tokens"])

    def test_usage_summed_when_captured(self):
        calls = [
            {"rag_enabled": True, "prompt_tokens": 100, "completion_tokens": 20},
            {"rag_enabled": True, "prompt_tokens": 50, "completion_tokens": 10},
        ]
        result = tally_usage(calls)
        self.assertEqual(result["rag_on"]["prompt_tokens"], 150)
        self.assertEqual(result["rag_on"]["completion_tokens"], 30)

    def test_estimate_cost_returns_none_for_unknown_model(self):
        self.assertIsNone(estimate_cost_usd("some-unreleased-model", 100, 100))

    def test_estimate_cost_returns_none_without_usage(self):
        self.assertIsNone(estimate_cost_usd("gpt-4o-mini", None, None))

    def test_estimate_cost_for_known_model(self):
        cost = estimate_cost_usd("gpt-4o-mini", 1000, 1000)
        self.assertAlmostEqual(cost, 0.00015 + 0.0006)

    def test_estimate_cost_for_gpt_6_luna(self):
        cost = estimate_cost_usd("gpt-6-luna", 1000, 1000)
        self.assertIsNotNone(cost)
        self.assertAlmostEqual(cost, 0.0001 + 0.0005)

    def test_estimate_cost_for_the_judge_on_the_anthropic_api(self):
        cost = estimate_cost_usd("claude-sonnet-5", 1_000_000, 1_000_000)
        self.assertIsNotNone(cost)
        self.assertAlmostEqual(cost, 2.00 + 10.00)


class BuildJudgeSourceTest(unittest.TestCase):
    """Runs tests/_eval_judge_source_helper.py in a subprocess -- see its
    docstring for why: _build_judge_source needs django.urls.resolve
    against the fixture app's own URLconf, and a real captured exception
    from an actual request, neither of which this suite's process can give
    it (see test_eval_fixtures.EvalFixtureUrlResolutionTest for the same
    constraint on a different function).
    """

    @classmethod
    def setUpClass(cls):
        proc = subprocess.run(
            [sys.executable, "-m", "tests._eval_judge_source_helper"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        cls.results = json.loads(proc.stdout.strip().splitlines()[-1])

    def _labels(self, fixture_name):
        return [entry["label"] for entry in self.results[fixture_name]]

    def _contents(self, fixture_name):
        return {entry["label"]: entry["content"] for entry in self.results[fixture_name]}

    def test_does_not_send_whole_modules(self):
        # none_attribute's failing function is latest_post; some other
        # view's body (e.g. prolific_authors, defined nowhere near it)
        # should not be along for the ride.
        contents = self._contents("none_attribute")
        views_content = "\n".join(
            content for label, content in contents.items() if "views.py" in label
        )
        self.assertIn("latest_post", views_content)
        self.assertNotIn("def prolific_authors", views_content)

    def test_includes_failing_function_and_url_pattern(self):
        contents = self._contents("none_attribute")
        labels = self._labels("none_attribute")
        self.assertTrue(any("views.py" in label for label in labels))
        self.assertTrue(any("urls.py" in label for label in labels))
        views_content = next(c for l, c in contents.items() if "views.py" in l)
        self.assertIn("def latest_post", views_content)
        urls_content = next(c for l, c in contents.items() if "urls.py" in l)
        self.assertIn("latest-post", urls_content)

    def test_recursion_fixture_points_at_the_models_method_not_views(self):
        # str_recursion's exception originates in models.py (Comment.summary),
        # not in the post_comments view -- the innermost project frame should
        # win over "wherever the URL routes".
        labels = self._labels("str_recursion")
        contents = self._contents("str_recursion")
        self.assertTrue(any("models.py" in label for label in labels))
        models_content = next(c for l, c in contents.items() if "models.py" in l)
        self.assertIn("def summary", models_content)

    def test_unexpected_kwarg_falls_back_to_routed_view_and_names_post_id(self):
        # The clearest regression case: the TypeError is raised in Django's
        # own dispatch code (no project frame exists for it at all), so this
        # must fall back to the routed view -- and the URL pattern must show
        # post_id is real, which is exactly what the judge was missing.
        contents = self._contents("unexpected_kwarg")
        views_content = next(c for l, c in contents.items() if "views.py" in l)
        self.assertIn("def post_preview", views_content)
        self.assertIn("post_id", views_content)
        urls_content = next(c for l, c in contents.items() if "urls.py" in l)
        self.assertIn("post_id", urls_content)

    def test_fixture_with_templates_field_gets_extra_source(self):
        labels = self._labels("url_name_typo")
        contents = self._contents("url_name_typo")
        self.assertIn("blog/related_posts.html", labels)
        self.assertIn("post-detial", contents["blog/related_posts.html"])

    def test_fixture_without_templates_field_gets_no_template_source(self):
        labels = self._labels("none_attribute")
        self.assertFalse(any(label.endswith(".html") for label in labels))


    def test_settings_fixture_gets_only_the_named_setting(self):
        labels = self._labels("missing_tag_library")
        label = "fixture_app/settings.py (INSTALLED_APPS)"
        self.assertIn(label, labels)
        content = self._contents("missing_tag_library")[label]
        self.assertTrue(content.startswith("INSTALLED_APPS = ["), content)
        self.assertIn('"django.contrib.auth"', content)
        # Appended last, so existing entries keep their order.
        self.assertEqual(labels[-1], label)
        for entry in self.results["missing_tag_library"]:
            for forbidden in ("SECRET_KEY", "DATABASES", "MIDDLEWARE"):
                self.assertNotIn(forbidden, entry["content"], entry["label"])

    def test_blog_located_fixture_gets_no_settings_entry(self):
        for name in ("none_attribute", "str_recursion"):
            self.assertFalse(
                any("settings.py" in label for label in self._labels(name)), name
            )


    def test_segments_match_sources_and_spans_point_at_content(self):
        for name, entries in self.results.items():
            for entry in entries:
                self.assertEqual(entry["segment_label"], entry["label"])
                self.assertEqual(entry["segment_content"], entry["content"])
                self.assertTrue(entry["spans"], (name, entry["label"]))
        for name in ("none_attribute", "str_recursion", "unexpected_kwarg"):
            for entry in self.results[name]:
                if "views.py" in entry["label"] or "models.py" in entry["label"] \
                        or "urls.py" in entry["label"]:
                    first_content_line = entry["content"].splitlines()[0].strip()
                    # The matched line may carry trailing text (a comma after a
                    # urls.py call) that the AST segment excludes.
                    self.assertTrue(
                        entry["span_first_lines"][0].strip().startswith(first_content_line),
                        (entry["label"], first_content_line),
                    )

    def test_template_span_covers_the_whole_file(self):
        entry = next(
            e for e in self.results["url_name_typo"]
            if e["label"] == "blog/related_posts.html"
        )
        (path, start, end), = entry["spans"]
        self.assertEqual(start, 1)
        with open(path) as f:
            self.assertEqual(end, len(f.read().splitlines()))


class ExtractSettingTest(unittest.TestCase):
    TEXT = (
        "DEBUG = True\n"
        "INSTALLED_APPS = [\n"
        '    "a",\n'
        '    "b",\n'
        "]\n"
        "MIDDLEWARE = []\n"
        "TYPED: list = [1]\n"
        "\n"
        "def f():\n"
        "    NESTED = 1\n"
        "\n"
        "class C:\n"
        "    CLS = 2\n"
    )

    def test_returns_exact_segment_for_list_assignment(self):
        self.assertEqual(
            _extract_setting(self.TEXT, "INSTALLED_APPS"),
            'INSTALLED_APPS = [\n    "a",\n    "b",\n]',
        )

    def test_handles_annotated_assignment(self):
        self.assertEqual(_extract_setting(self.TEXT, "TYPED"), "TYPED: list = [1]")

    def test_missing_name_returns_none(self):
        self.assertIsNone(_extract_setting(self.TEXT, "SECRET_KEY"))

    def test_ignores_nested_assignments(self):
        self.assertIsNone(_extract_setting(self.TEXT, "NESTED"))
        self.assertIsNone(_extract_setting(self.TEXT, "CLS"))

    def test_does_not_return_neighbouring_setting(self):
        segment = _extract_setting(self.TEXT, "INSTALLED_APPS")
        self.assertNotIn("MIDDLEWARE", segment)
        self.assertNotIn("DEBUG", segment)


class _FakeFixture:
    name = "fake"

    def __init__(self, location):
        self.expected_fix_location = location


class SettingsSourceTest(unittest.TestCase):
    def test_non_settings_location_adds_nothing(self):
        for location in (
            "blog/views.py:latest_post",
            "blog/models.py:Comment",
            "blog/templates/blog/post_archive.html",
        ):
            self.assertIsNone(_settings_source(_FakeFixture(location)), location)

    def test_settings_location_without_name_raises(self):
        with self.assertRaises(RuntimeError):
            _settings_source(_FakeFixture("fixture_app/settings.py"))
        with self.assertRaises(RuntimeError):
            _settings_source(_FakeFixture("fixture_app/settings.py:"))

    def test_unknown_setting_raises(self):
        with self.assertRaises(RuntimeError):
            _settings_source(_FakeFixture("fixture_app/settings.py:NOPE_NOT_A_SETTING"))

    def test_missing_file_raises(self):
        with self.assertRaises(RuntimeError):
            _settings_source(_FakeFixture("fixture_app/nope/settings.py:INSTALLED_APPS"))

    def test_known_setting_is_labelled_path_and_name(self):
        label, content = _settings_source(
            _FakeFixture("fixture_app/settings.py:INSTALLED_APPS")
        )
        self.assertEqual(label, "fixture_app/settings.py (INSTALLED_APPS)")
        self.assertTrue(content.startswith("INSTALLED_APPS = ["))


class JudgeAllSourceTextsTest(unittest.TestCase):
    def _calls(self, name):
        return [
            {
                "fixture": name,
                "rag_enabled": rag,
                "run_index": 0,
                "traceback": "tb",
                "explanation": f"{name}/{rag}",
            }
            for rag in (False, True)
        ]

    def test_given_texts_reach_compare_and_builder_is_not_called(self):
        fixture = FIXTURES_BY_NAME["none_attribute"]
        with patch("evals.judge.get_judge_client", return_value=object()), patch(
            "evals.judge.get_judge_model", return_value="m"
        ), patch("evals.judge.compare", return_value={"fixture": fixture.name}) as compare, patch(
            "evals.run._build_judge_source"
        ) as build:
            judge_all(
                [fixture],
                self._calls(fixture.name),
                {},
                seed=1,
                source_texts={fixture.name: "GIVEN TEXT"},
            )
        build.assert_not_called()
        self.assertEqual(compare.call_args[0][4], "GIVEN TEXT")

    def prompts(self, calls, **options):
        """What the judge is sent for `calls` of none_attribute, with a made-up
        source and all but the API mocked away.
        """
        fixture = dataclasses.replace(
            FIXTURES_BY_NAME["none_attribute"],
            expected_cause="author is None", expected_fix_location="blog/views.py:post_detail",
        )
        segments = [
            JudgeSegment("blog/views.py (post_detail)", "def post_detail():\n    1\n", ()),
            JudgeSegment("blog/urls.py (post_detail route)", 'path("<int:pk>/")', ()),
        ]
        client = MagicMock()
        with patch("evals.judge.get_judge_client", return_value=client), patch(
            "evals.judge.get_judge_model", return_value="m"
        ):
            judge_all(
                [fixture], calls, {}, seed=1,
                source_texts=_source_texts_from_segments({fixture.name: segments}), **options,
            )
        return [
            call.kwargs["messages"][0]["content"]
            for call in client.chat.completions.create.call_args_list
        ]

    def test_the_synthetic_prompt_is_unchanged(self):
        """Not by a byte from what 175c720 sent, before judge_all() could be given
        a source per comparison. Only a deliberate change to the judge prompt or
        to how the source is laid out may change this hash.
        """
        [prompt] = self.prompts(self._calls("none_attribute"))
        self.assertEqual(
            hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "928ffbee69111a9bc296a229115f48f5564dad665234478a778d81fa08185b6a",
        )

    def test_a_text_for_one_comparison(self):
        calls = [
            {**call, "run_index": run_index}
            for run_index in (0, 1) for call in self._calls("none_attribute")
        ]
        before = self.prompts(calls)
        after = self.prompts(calls, comparison_texts={("none_attribute", 1): "ITS OWN"})
        self.assertEqual(after[0], before[0])
        self.assertIn("## Relevant project source\n\nITS OWN\n\n## Explanation A", after[1])
        self.assertNotIn("ITS OWN", before[1])

    def test_build_judge_sources_formats_per_fixture(self):
        fixtures = [FIXTURES_BY_NAME["none_attribute"], FIXTURES_BY_NAME["str_recursion"]]
        with patch("evals.run._build_judge_source", return_value=[("lbl", "body")]) as build:
            texts = build_judge_sources(fixtures, {})
        self.assertEqual(set(texts), {f.name for f in fixtures})
        self.assertEqual(build.call_count, 2)
        self.assertEqual(texts["none_attribute"], "### lbl\n```\nbody\n```")


class JudgeAllConcurrencyTest(unittest.TestCase):
    """judge_all with a fake judge: position draws happen up front, in
    order, independent of concurrency, and results keep job order.
    """

    FIXTURE_NAMES = ("none_attribute", "str_recursion", "bad_lookup")
    RUNS = 3
    SEED = 20260711

    def _calls(self):
        return [
            {
                "fixture": name,
                "rag_enabled": rag,
                "run_index": run,
                "traceback": "tb",
                "explanation": f"{name}/{rag}/{run}",
            }
            for name in self.FIXTURE_NAMES
            for rag in (False, True)
            for run in range(self.RUNS)
        ]

    def _run(self, concurrency, scramble=True):
        """Returns (judgments, draws_before_first_call, call_order)."""
        fixtures = [FIXTURES_BY_NAME[n] for n in self.FIXTURE_NAMES]
        draws = []
        lock = threading.Lock()
        state = {"draws_at_first_call": None}
        call_order = []

        class CountingRandom(random.Random):
            def random(self):
                value = super().random()
                draws.append(value)
                return value

        def fake_compare(client, model, tb, fixture, source, off, on, rag_on_is_a=None, **kw):
            with lock:
                if state["draws_at_first_call"] is None:
                    state["draws_at_first_call"] = len(draws)
                call_order.append((fixture.name, off))
            if scramble:
                # Finish out of submission order: later jobs return sooner.
                time.sleep(0.02 if off.endswith("/0") else 0.0)
            return {
                "fixture": fixture.name,
                "run_index": None,
                "rag_on_is_a": rag_on_is_a,
                "off": off,
                "on": on,
                "retries": 0,
            }

        with patch("evals.judge.get_judge_client", return_value=object()), patch(
            "evals.judge.get_judge_model", return_value="m"
        ), patch("evals.judge.compare", side_effect=fake_compare), patch(
            "evals.run._build_judge_source", return_value=[]
        ), patch("evals.run.random.Random", CountingRandom):
            judgments = judge_all(
                fixtures, self._calls(), {}, concurrency=concurrency, seed=self.SEED
            )
        return judgments, state["draws_at_first_call"], call_order

    def test_all_draws_happen_before_the_first_judge_call(self):
        total = len(self.FIXTURE_NAMES) * self.RUNS
        for n in (1, 4, 8):
            _, draws_at_first_call, _ = self._run(n)
            self.assertEqual(draws_at_first_call, total, f"N={n}")

    def test_positions_match_the_seeded_rng_in_fixture_then_run_order(self):
        reference = random.Random(self.SEED)
        expected = [
            reference.random() < 0.5
            for _ in range(len(self.FIXTURE_NAMES) * self.RUNS)
        ]
        for n in (1, 2, 8, 32):
            judgments, _, _ = self._run(n)
            self.assertEqual([j["rag_on_is_a"] for j in judgments], expected, f"N={n}")

    def test_results_keep_comparison_order_even_when_completion_order_differs(self):
        expected_order = [
            (name, run) for name in self.FIXTURE_NAMES for run in range(self.RUNS)
        ]
        for n in (1, 8):
            judgments, _, _ = self._run(n)
            self.assertEqual(
                [(j["fixture"], j["run_index"]) for j in judgments], expected_order, f"N={n}"
            )
            self.assertEqual(
                [j["off"] for j in judgments],
                [f"{name}/False/{run}" for name, run in expected_order],
            )

    def test_concurrency_one_calls_in_order(self):
        _, _, call_order = self._run(1)
        self.assertEqual(
            [name for name, _ in call_order],
            [name for name in self.FIXTURE_NAMES for _ in range(self.RUNS)],
        )

    def test_concurrency_actually_overlaps_calls(self):
        active = {"now": 0, "peak": 0}
        lock = threading.Lock()

        def fake_compare(*args, **kwargs):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return {"fixture": "x", "retries": 0}

        fixtures = [FIXTURES_BY_NAME[n] for n in self.FIXTURE_NAMES]
        with patch("evals.judge.get_judge_client", return_value=object()), patch(
            "evals.judge.get_judge_model", return_value="m"
        ), patch("evals.judge.compare", side_effect=fake_compare), patch(
            "evals.run._build_judge_source", return_value=[]
        ):
            judge_all(fixtures, self._calls(), {}, concurrency=4, seed=1)
        self.assertGreater(active["peak"], 1)
        self.assertLessEqual(active["peak"], 4)


def _skipped(group, sides):
    return {
        "group": group,
        "judge_failure": False,
        "judgment_skipped": True,
        "generation_failed_sides": sides,
        "rag_on_is_a": True,
        "retries": 0,
    }


class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        if isinstance(self._body, ValueError):
            raise self._body
        return self._body


class GenerationFailureRecordingTest(unittest.TestCase):
    """run_fixture flags calls with no usable explanation."""

    def _run(self, response, generation_error=None):
        fixture = FIXTURES_BY_NAME["none_attribute"]
        captured = {
            "exc_type": AttributeError,
            "exception": None,
            "traceback": "tb",
            "prompt_tokens": None,
            "completion_tokens": None,
            "generation_error": generation_error,
        }
        with patch("evals.run._capture_call", return_value=(response, captured)):
            call, _ = run_fixture(object(), fixture, False, 0)
        return call

    def test_null_explanation_is_a_failure(self):
        call = self._run(
            _FakeResponse(500, {"message": None}), generation_error="the model returned an empty response"
        )
        self.assertTrue(call["generation_failed"])
        self.assertEqual(call["generation_error"], "the model returned an empty response")
        self.assertIsNone(call["explanation"])

    def test_whitespace_only_explanation_is_a_failure(self):
        call = self._run(_FakeResponse(500, {"message": "  \n\t "}))
        self.assertTrue(call["generation_failed"])
        self.assertIsNone(call["generation_error"])

    def test_empty_string_and_non_json_bodies_are_failures(self):
        self.assertTrue(self._run(_FakeResponse(500, {"message": ""}))["generation_failed"])
        self.assertTrue(self._run(_FakeResponse(500, ValueError("bad")))["generation_failed"])

    def test_real_explanation_is_not_a_failure(self):
        call = self._run(_FakeResponse(500, {"message": "Because None has no attribute."}))
        self.assertFalse(call["generation_failed"])
        self.assertIsNone(call["generation_error"])


class GenerationErrorCaptureTest(unittest.TestCase):
    def test_parses_reason_from_middleware_line(self):
        text = "noise\nFailed to get an explanation from the model API: Error code: 404 - model not found\n"
        self.assertEqual(
            parse_generation_error(text), "Error code: 404 - model not found"
        )

    def test_no_failure_line_is_none(self):
        self.assertIsNone(parse_generation_error("Error explanation (m):\n fine\n"))
        self.assertIsNone(parse_generation_error(""))

    def test_capture_call_records_reason_and_still_prints(self):
        import contextlib
        import io

        outer = io.StringIO()

        def fn():
            print("Failed to get an explanation from the model API:", ValueError("boom"))
            return "ok"

        with contextlib.redirect_stdout(outer):
            result, captured = _capture_call(fn)
        self.assertEqual(result, "ok")
        self.assertEqual(captured["generation_error"], "boom")
        self.assertIn("boom", outer.getvalue())

    def test_capture_call_without_failure_leaves_error_null(self):
        _, captured = _capture_call(lambda: None)
        self.assertIsNone(captured["generation_error"])


class IsGenerationFailureTest(unittest.TestCase):
    def test_flag_wins_when_present(self):
        self.assertTrue(is_generation_failure({"generation_failed": True, "explanation": "x"}))
        self.assertFalse(is_generation_failure({"generation_failed": False, "explanation": None}))

    def test_older_records_without_the_flag_fall_back_to_the_explanation(self):
        self.assertTrue(is_generation_failure({"explanation": None}))
        self.assertTrue(is_generation_failure({"explanation": "   "}))
        self.assertFalse(is_generation_failure({"explanation": "real"}))


class JudgeSkipTest(unittest.TestCase):
    """judge_all never calls the judge for a pair with a failed side."""

    def _judge(self, off_explanation, on_explanation, **extra):
        fixture = FIXTURES_BY_NAME["none_attribute"]

        def call(rag, explanation):
            record = {
                "fixture": fixture.name,
                "rag_enabled": rag,
                "run_index": 0,
                "traceback": "tb",
                "explanation": explanation,
            }
            record.update(extra.get("on" if rag else "off", {}))
            return record

        calls = [call(False, off_explanation), call(True, on_explanation)]
        with patch("evals.judge.get_judge_client", return_value=object()), patch(
            "evals.judge.get_judge_model", return_value="m"
        ), patch("evals.judge.compare", return_value={"fixture": fixture.name}) as compare, patch(
            "evals.run._build_judge_source", return_value=[]
        ):
            judgments = judge_all([fixture], calls, {}, seed=1)
        return judgments, compare

    def test_neither_fails_judges_as_before(self):
        judgments, compare = self._judge("off text", "on text")
        compare.assert_called_once()
        self.assertEqual(len(judgments), 1)
        self.assertNotIn("judgment_skipped", judgments[0])

    def test_rag_on_failure_skips_the_judge(self):
        judgments, compare = self._judge("off text", None)
        compare.assert_not_called()
        self.assertTrue(judgments[0]["judgment_skipped"])
        self.assertEqual(judgments[0]["generation_failed_sides"], ["rag_on"])
        self.assertFalse(judgments[0]["judge_failure"])

    def test_rag_off_failure_skips_the_judge(self):
        judgments, compare = self._judge("", "on text")
        compare.assert_not_called()
        self.assertEqual(judgments[0]["generation_failed_sides"], ["rag_off"])

    def test_both_failing_skips_and_names_both_sides(self):
        judgments, compare = self._judge(None, None)
        compare.assert_not_called()
        self.assertEqual(
            sorted(judgments[0]["generation_failed_sides"]), ["rag_off", "rag_on"]
        )

    def test_whitespace_only_explanation_skips_the_judge(self):
        judgments, compare = self._judge("  \n ", "on text")
        compare.assert_not_called()
        self.assertEqual(judgments[0]["generation_failed_sides"], ["rag_off"])

    def test_recorded_flag_skips_even_with_text_present(self):
        judgments, compare = self._judge("off", "on", on={"generation_failed": True})
        compare.assert_not_called()
        self.assertEqual(judgments[0]["generation_failed_sides"], ["rag_on"])

    def test_skipped_record_keeps_identifying_fields(self):
        judgments, _ = self._judge(None, "on text")
        j = judgments[0]
        self.assertEqual((j["fixture"], j["group"], j["run_index"]), ("none_attribute", FIXTURES_BY_NAME["none_attribute"].group, 0))


class SkippedPairTallyTest(unittest.TestCase):
    def test_skipped_pairs_count_toward_no_group(self):
        judgments = [
            _judgment("A", "rag_on", rag_on_is_a=True),
            _skipped("A", ["rag_on"]),
            _skipped("B", ["rag_on", "rag_off"]),
        ]
        result = tally_judgments(judgments)
        self.assertEqual(result["skipped_pairs"], 2)
        self.assertEqual(result["judge_failures"], 0)
        self.assertEqual(result["wins_by_group"]["A"], {"rag_on": 1, "rag_off": 0, "tie": 0})
        self.assertEqual(result["wins_by_group"]["B"], {"rag_on": 0, "rag_off": 0, "tie": 0})
        self.assertEqual(
            sum(result["question_yes_counts_by_group"]["B"]["rag_on"].values()), 0
        )

    def test_no_skips_reports_zero(self):
        self.assertEqual(tally_judgments([_judgment("A", "tie")])["skipped_pairs"], 0)

    def test_tally_generation_counts_failures(self):
        calls = [
            {"explanation": "ok", "generation_failed": False},
            {"explanation": None, "generation_failed": True},
            {"explanation": "  "},  # older record, no flag
        ]
        self.assertEqual(tally_generation(calls), {"failures": 2, "calls": 3})

    def test_summary_prints_generation_lines_and_excludes_skips_from_incomplete(self):
        import contextlib
        import io

        from evals.run import print_summary

        calls = [
            {"explanation": None, "generation_failed": True, "rag_enabled": False,
             "latency_seconds": 1.0, "prompt_tokens": None, "completion_tokens": None},
            {"explanation": None, "generation_failed": True, "rag_enabled": True,
             "latency_seconds": 1.0, "prompt_tokens": None, "completion_tokens": None},
        ]
        # Skipped pairs stay out of the judge-failure ratio: 1 judged, 0 failed.
        judgments = [_judgment("A", "tie"), _skipped("A", ["rag_on", "rag_off"])]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_summary([], calls, judgments, "g", "j")
        text = out.getvalue()
        self.assertIn("Generation failures: 2 of 2 calls", text)
        self.assertIn("Skipped pairs (generation failure, not judged): 1", text)
        self.assertNotIn("RUN INCOMPLETE", text)

    def test_all_pairs_skipped_prints_run_incomplete_without_dividing_by_zero(self):
        import contextlib
        import io

        from evals.run import print_summary

        calls = [
            {"explanation": None, "generation_failed": True, "rag_enabled": flag,
             "latency_seconds": 1.0, "prompt_tokens": None, "completion_tokens": None}
            for flag in (False, True)
        ]
        judgments = [_skipped("A", ["rag_on", "rag_off"]), _skipped("B", ["rag_on"])]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_summary([], calls, judgments, "g", "j")
        text = out.getvalue()
        self.assertIn("RUN INCOMPLETE: all 2 pair(s) were skipped", text)
        self.assertNotIn("Wins by group", text)

    def test_no_judgments_at_all_is_not_flagged_incomplete(self):
        import contextlib
        import io

        from evals.run import print_summary

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_summary([], [], [], "g", "j")
        self.assertNotIn("RUN INCOMPLETE", out.getvalue())


class TallyRetriesTest(unittest.TestCase):

    def test_sums_per_judgment_retries_and_tolerates_missing(self):
        self.assertEqual(
            tally_retries([{"retries": 2}, {"retries": 0}, {}, {"retries": None}, {"retries": 1}]),
            3,
        )

    def test_in_flight_retries_are_summed_the_same_way(self):
        self.assertEqual(
            tally_in_flight_retries([{"retries": 9, "in_flight_retries": 4}, {"retries": 2}, {
                "in_flight_retries": 1}]),
            5,
        )

    def test_summary_mentions_in_flight_retries_only_if_there_were_any(self):
        for count, printed in ((0, False), (3, True)):
            out = io.StringIO()
            with self.subTest(count), contextlib.redirect_stdout(out):
                print_summary([], [], [{**_judgment("A", "tie"), "in_flight_retries": count}], "g", "j")
            text = out.getvalue()
            self.assertEqual(f"In-flight budget retries: {count}" in text, printed)
            self.assertEqual("lower --judge-concurrency" in text, printed)


class JudgeFailuresTest(unittest.TestCase):
    """What a run with judge failures says first, and exits with."""

    FAILED = {"group": "A", "judge_failure": True, "error": "bad"}

    def _first_line(self, judgments):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            print_summary([], [], judgments, "g", "j")
        return out.getvalue().split("\n")[0], out.getvalue()

    def _exit_status(self, results):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "results.json"
            path.write_text(json.dumps(results), encoding="utf-8")
            return exit_status(path)

    def test_the_banner_comes_first(self):
        # A skipped pair is no comparison, and no failure.
        judgments = [_judgment("A", "tie")] * 3 + [self.FAILED, _skipped("A", ["rag_on"])]
        first_line, text = self._first_line(judgments)
        self.assertEqual(
            first_line,
            "JUDGE FAILURES: 1 of 4 comparisons have no verdict. This run is incomplete.",
        )
        # The rule for failures above a third is another matter.
        self.assertNotIn("RUN INCOMPLETE", text)
        self.assertIn("Wins by group", text)
        self.assertEqual(self._exit_status({"judgments": judgments}), 1)

    def test_a_run_that_is_mostly_failures_says_both(self):
        first_line, text = self._first_line([self.FAILED])
        self.assertTrue(first_line.startswith("JUDGE FAILURES: 1 of 1 "))
        self.assertIn("RUN INCOMPLETE: 1/1 judge calls failed", text)

    def test_no_failures(self):
        judgments = [_judgment("A", "tie"), _skipped("A", ["rag_on"])]
        first_line, text = self._first_line(judgments)
        self.assertEqual(first_line, "")
        self.assertNotIn("JUDGE FAILURES", text)
        self.assertEqual(self._exit_status({"judgments": judgments}), 0)

    def test_nothing_judged(self):
        self.assertEqual(self._exit_status({"calls": []}), 0)
        self.assertEqual(exit_status(None), 0)


class FixtureSettingsModelTest(unittest.TestCase):
    """The fixture app's settings resolve OPENAI_MODEL from the environment."""

    SETTINGS_PATH = os.path.join(REPO_ROOT, "evals", "fixture_app", "settings.py")

    def _model(self, **env):
        with patch.dict(os.environ, env):
            if "OPENAI_MODEL" not in env:
                os.environ.pop("OPENAI_MODEL", None)
            return runpy.run_path(self.SETTINGS_PATH)["OPENAI_MODEL"]

    def test_reads_env_var(self):
        self.assertEqual(self._model(OPENAI_MODEL="some-other-model"), "some-other-model")

    def test_unset_falls_back_to_default(self):
        self.assertEqual(self._model(), "gpt-6-luna")

    def test_empty_string_falls_back_to_default(self):
        self.assertEqual(self._model(OPENAI_MODEL=""), "gpt-6-luna")


class EvalHarnessEndToEndTest(unittest.TestCase):
    """Runs evals.run.main() in a subprocess with the generator (chat +
    embeddings) and the judge fully mocked
    (tests/_eval_harness_e2e_runner.py), and asserts the results file it
    writes has the shape evals/run.py's main() actually produces.

    This is the harness's proof of runnability per section 6: the real
    OpenAI and judge APIs are unavailable in this environment, so this is
    the closest thing to actually running it end to end.

    Subprocess, not in-process, because evals.run.main() calls
    django.setup() against the fixture app's settings (blog in
    INSTALLED_APPS), which this test suite process's already-populated app
    registry (test_settings) cannot accommodate -- see
    tests/_eval_harness_e2e_runner.py's docstring.
    """

    @requires_sqlite_vec
    def test_mocked_run_writes_results_file_with_expected_shape(self):
        results_dir = os.path.join(REPO_ROOT, "evals", "results")
        os.makedirs(results_dir, exist_ok=True)
        before = set(glob.glob(os.path.join(results_dir, "*.json")))

        log_fd, compare_log = tempfile.mkstemp(suffix=".json")
        os.close(log_fd)
        self.addCleanup(lambda: os.path.exists(compare_log) and os.remove(compare_log))
        env = dict(os.environ, EVAL_E2E_COMPARE_LOG=compare_log)
        proc = subprocess.run(
            [sys.executable, "-m", "tests._eval_harness_e2e_runner", "--runs", "1"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

        after = set(glob.glob(os.path.join(results_dir, "*.json")))
        new_files = list(after - before)
        self.assertEqual(len(new_files), 1, new_files)
        result_path = new_files[0]
        self.addCleanup(lambda: os.path.exists(result_path) and os.remove(result_path))

        with open(result_path) as f:
            data = json.load(f)

        for key in (
            "timestamp",
            "git_sha",
            "generator_model",
            "judge_model",
            "runs",
            "seed",
            "timing",
            "judge_retries_total",
            "judge_sources",
            "calls",
            "judgments",
        ):
            self.assertIn(key, data)

        with open(compare_log) as f:
            received = json.load(f)
        run_fixtures = {call["fixture"] for call in data["calls"]}
        self.assertEqual(set(data["judge_sources"]), run_fixtures)
        for name, entry in data["judge_sources"].items():
            self.assertEqual(
                entry["sha256"], hashlib.sha256(entry["text"].encode("utf-8")).hexdigest()
            )
            self.assertEqual(received[name], [entry["text"]], name)
        self.assertEqual(data["judge_retries_total"], 0)
        self.assertEqual(data["timing"]["judge_concurrency"], 8)
        self.assertGreaterEqual(data["timing"]["generator_seconds"], 0)
        self.assertGreaterEqual(data["timing"]["judge_seconds"], 0)

        self.assertEqual(data["generator_model"], "gpt-6-luna")
        self.assertEqual(data["judge_model"], "judge-test-model")
        self.assertEqual(len(data["calls"]), 30)  # 15 fixtures x 2 RAG states x 1 run
        self.assertEqual(len(data["judgments"]), 15)

        rag_states = {call["rag_enabled"] for call in data["calls"]}
        self.assertEqual(rag_states, {True, False})

        call_keys = {
            "fixture",
            "group",
            "rag_enabled",
            "run_index",
            "explanation",
            "traceback",
            "latency_seconds",
            "prompt_tokens",
            "completion_tokens",
            "status_code",
            "generation_failed",
            "generation_error",
        }
        for call in data["calls"]:
            self.assertTrue(call_keys.issubset(call.keys()), call)
            self.assertEqual(call["status_code"], 500)
            self.assertFalse(call["generation_failed"])
            self.assertIsNone(call["generation_error"])
            self.assertEqual(call["explanation"], "Mocked generator explanation.")
            self.assertEqual(call["prompt_tokens"], 10)
            self.assertEqual(call["completion_tokens"], 5)

        judgment_keys = {
            "fixture",
            "group",
            "judge_failure",
            "rag_on_is_a",
            "winner",
            "winner_side",
            "a",
            "b",
            "reasoning",
            "run_index",
            "retries",
        }
        for judgment in data["judgments"]:
            self.assertTrue(judgment_keys.issubset(judgment.keys()), judgment)
            self.assertFalse(judgment["judge_failure"])
            self.assertIn(judgment["winner_side"], ("rag_on", "rag_off", "tie"))
            # The core regression this guards against: claims (see
            # _eval_harness_e2e_runner.py's JUDGE_RESPONSE_TEXT) surviving
            # compare() -> the results dict -> json.dumps -> disk -> back.
            self.assertEqual(
                judgment["a"]["claims"],
                [{"claim": "the fix is in the view function", "status": "verified"}],
            )
            self.assertEqual(
                judgment["b"]["claims"],
                [{"claim": "the fix is elsewhere", "status": "contradicted"}],
            )
            self.assertTrue(judgment["a"]["no_fabrication"])
            self.assertFalse(judgment["b"]["no_fabrication"])

    @requires_sqlite_vec
    def test_judge_failures_give_exit_status_1_after_the_results_file(self):
        proc = subprocess.run(
            [sys.executable, "-m", "tests._eval_harness_e2e_runner", "--fixture", "none_attribute"],
            cwd=REPO_ROOT,
            env=dict(os.environ, EVAL_E2E_JUDGE_FAILS="1"),
            capture_output=True,
            text=True,
            timeout=180,
        )
        written = re.search(r"^Wrote (.+)\n(.*)$", proc.stdout, re.M)
        self.assertIsNotNone(written, proc.stdout + proc.stderr)
        path = Path(written[1])
        self.addCleanup(path.unlink)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertTrue(json.loads(path.read_text())["judgments"][0]["judge_failure"])
        self.assertTrue(written[2].startswith("JUDGE FAILURES: 1 of 1 comparisons"), written[2])


class RetrievalCaptureHandlerTest(unittest.TestCase):
    def _record(self, **extra):
        record = logging.LogRecord("explain_errors.x", logging.DEBUG, "f", 1, "m", (), None)
        for key, value in extra.items():
            setattr(record, key, value)
        return record

    def test_keeps_payload_and_ignores_other_records(self):
        handler = _RetrievalCaptureHandler()
        self.assertIsNone(handler.retrieval)
        payload = {"top_k": 2, "candidates": []}
        handler.emit(self._record(explain_errors_retrieval=payload))
        handler.emit(self._record())
        self.assertIs(handler.retrieval, payload)

    def test_capture_call_stores_retrieval_and_removes_handler(self):
        payload = {"top_k": 1, "candidates": [{"file_path": "a.py"}]}
        logger = logging.getLogger("explain_errors")
        before = list(logger.handlers)

        def fn():
            logging.getLogger("explain_errors.rag.retriever").debug(
                "x", extra={"explain_errors_retrieval": payload}
            )
            return "ok"

        result, captured = _capture_call(fn)
        self.assertEqual(result, "ok")
        self.assertEqual(captured["retrieval"], payload)
        self.assertEqual(logger.handlers, before)

    def test_capture_call_retrieval_none_without_record(self):
        _result, captured = _capture_call(lambda: None)
        self.assertIsNone(captured["retrieval"])


class RunFixtureRetrievalTest(unittest.TestCase):
    def _run(self, rag_enabled):
        fixture = FIXTURES_BY_NAME["none_attribute"]
        payload = {"top_k": 4, "candidates": []}
        captured = {
            "exc_type": AttributeError,
            "exception": None,
            "traceback": "tb",
            "prompt_tokens": None,
            "completion_tokens": None,
            "generation_error": None,
            "retrieval": payload,
        }
        response = _FakeResponse(500, {"message": "text"})
        with patch("evals.run._capture_call", return_value=(response, captured)):
            call, _ = run_fixture(object(), fixture, rag_enabled, 0)
        return call, payload

    def test_rag_on_record_has_retrieval(self):
        call, payload = self._run(True)
        self.assertIs(call["retrieval"], payload)

    def test_rag_off_record_has_no_retrieval_key(self):
        call, _ = self._run(False)
        self.assertNotIn("retrieval", call)


class SpansIntersectTest(unittest.TestCase):
    def test_intersecting_range_same_file(self):
        self.assertTrue(spans_intersect(("/p/a.py", 1, 10), ("/p/a.py", 5, 20)))

    def test_shared_boundary_line_counts(self):
        self.assertTrue(spans_intersect(("/p/a.py", 1, 10), ("/p/a.py", 10, 20)))

    def test_disjoint_range_same_file(self):
        self.assertFalse(spans_intersect(("/p/a.py", 1, 9), ("/p/a.py", 10, 20)))

    def test_different_file_same_range(self):
        self.assertFalse(spans_intersect(("/p/a.py", 1, 10), ("/p/b.py", 1, 10)))

    def test_redundant_path_component_matches(self):
        self.assertTrue(spans_intersect(("/p/./a.py", 1, 10), ("/p/a.py", 2, 3)))


def _cand(path, start, end, returned=True):
    return {
        "file_path": path, "start_line": start, "end_line": end,
        "rank": 1, "survived_cut": returned, "returned": returned,
    }


def _segments(*spans):
    return [JudgeSegment("lbl", "body", tuple(spans))]


class ComparisonOverlapTest(unittest.TestCase):
    def test_overlap(self):
        retrieval = {"top_k": 4, "candidates": [_cand("/p/a.py", 5, 15)]}
        self.assertEqual(
            comparison_overlap(retrieval, _segments(("/p/a.py", 10, 12))), "overlap"
        )

    def test_no_overlap(self):
        retrieval = {"top_k": 4, "candidates": [_cand("/p/a.py", 20, 30)]}
        self.assertEqual(
            comparison_overlap(retrieval, _segments(("/p/a.py", 10, 12))), "no_overlap"
        )

    def test_unknown_inputs(self):
        segs = _segments(("/p/a.py", 1, 2))
        self.assertEqual(comparison_overlap(None, segs), "unknown")
        self.assertEqual(comparison_overlap({"top_k": 1}, segs), "unknown")
        self.assertEqual(comparison_overlap({"candidates": []}, None), "unknown")

    def test_not_returned_candidate_does_not_count(self):
        retrieval = {
            "top_k": 4,
            "candidates": [_cand("/p/a.py", 5, 15, returned=False)],
        }
        self.assertEqual(
            comparison_overlap(retrieval, _segments(("/p/a.py", 10, 12))), "no_overlap"
        )


class TagOverlapTest(unittest.TestCase):
    def _call(self, fixture, run_index, retrieval=..., rag_enabled=True):
        call = {"fixture": fixture, "run_index": run_index, "rag_enabled": rag_enabled}
        if retrieval is not ...:
            call["retrieval"] = retrieval
        return call

    def test_tags_by_fixture_and_run_index(self):
        hit = {"top_k": 1, "candidates": [_cand("/p/a.py", 1, 5)]}
        miss = {"top_k": 1, "candidates": [_cand("/p/z.py", 1, 5)]}
        calls = [
            self._call("f", 0, hit), self._call("f", 1, miss),
            self._call("f", 0, miss, rag_enabled=False),
        ]
        judgments = [{"fixture": "f", "run_index": 0}, {"fixture": "f", "run_index": 1}]
        tag_overlap(judgments, calls, {"f": _segments(("/p/a.py", 1, 2))})
        self.assertEqual([j["overlap"] for j in judgments], ["overlap", "no_overlap"])

    def test_old_format_and_missing_segments_are_unknown(self):
        judgments = [
            {"fixture": "f", "run_index": 0},
            {"fixture": "g", "run_index": 0},
            {"fixture": "h", "run_index": 0},
        ]
        calls = [
            self._call("f", 0),  # no "retrieval" key
            self._call("g", 0, {"top_k": 1, "candidates": []}),  # no segments for g
        ]
        tag_overlap(judgments, calls, {"f": _segments(("/p/a.py", 1, 2))})
        self.assertEqual([j["overlap"] for j in judgments], ["unknown"] * 3)


def _scored(group, overlap, winner, rag_on_is_a, on_yes=(), off_yes=()):
    from evals.judge import QUESTION_KEYS

    def answers(yes):
        result = {key: key in yes for key in QUESTION_KEYS}
        result["claims"] = []
        return result
    on, off = answers(on_yes), answers(off_yes)
    j = {
        "group": group, "winner_side": winner, "rag_on_is_a": rag_on_is_a,
        "judge_failure": False,
        "a": on if rag_on_is_a else off, "b": off if rag_on_is_a else on,
    }
    if overlap is not None:
        j["overlap"] = overlap
    return j


class TallyOverlapSplitTest(unittest.TestCase):
    def test_empty_input_gives_zeroed_cells(self):
        split = tally_overlap_split([])
        self.assertEqual(split["unknown"], 0)
        for group in ("A", "B"):
            for value in ("overlap", "no_overlap"):
                cell = split["by_group"][group][value]
                self.assertEqual(cell["comparisons"], 0)
                self.assertEqual(cell["wins"], {"rag_on": 0, "rag_off": 0, "tie": 0})
                self.assertEqual(cell["no_fabrication"], {"rag_on": 0, "rag_off": 0})
                self.assertEqual(cell["points_to_fix_location"], {"rag_on": 0, "rag_off": 0})

    def test_counts_map_through_rag_on_is_a(self):
        both = ("no_fabrication", "points_to_fix_location")
        split = tally_overlap_split([
            _scored("A", "overlap", "rag_on", True, on_yes=both),
            _scored("A", "overlap", "rag_off", False, on_yes=("no_fabrication",), off_yes=both),
            _scored("B", "no_overlap", "tie", False, off_yes=("points_to_fix_location",)),
        ])
        cell = split["by_group"]["A"]["overlap"]
        self.assertEqual(cell["comparisons"], 2)
        self.assertEqual(cell["wins"], {"rag_on": 1, "rag_off": 1, "tie": 0})
        self.assertEqual(cell["no_fabrication"], {"rag_on": 2, "rag_off": 1})
        self.assertEqual(cell["points_to_fix_location"], {"rag_on": 1, "rag_off": 1})
        other = split["by_group"]["B"]["no_overlap"]
        self.assertEqual(other["comparisons"], 1)
        self.assertEqual(other["wins"]["tie"], 1)
        self.assertEqual(other["points_to_fix_location"], {"rag_on": 0, "rag_off": 1})
        self.assertEqual(split["by_group"]["B"]["overlap"]["comparisons"], 0)
        self.assertIsInstance(cell["comparisons"], int)

    def test_skips_failures_and_counts_unknown_separately(self):
        skipped = {"group": "A", "judgment_skipped": True, "overlap": "overlap"}
        failed = {"group": "A", "judge_failure": True, "overlap": "overlap"}
        split = tally_overlap_split([
            skipped, failed,
            _scored("A", None, "rag_on", True),
            _scored("A", "unknown", "rag_on", True),
            _scored("B", "overlap", "rag_on", True),
        ])
        self.assertEqual(split["unknown"], 2)
        self.assertEqual(split["by_group"]["A"]["overlap"]["comparisons"], 0)
        self.assertEqual(split["by_group"]["B"]["overlap"]["comparisons"], 1)


class OverlapSplitReportingTest(unittest.TestCase):
    def _print(self, judgments, calls=()):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        fixtures = [FIXTURES_BY_NAME["none_attribute"]]
        with redirect_stdout(buf):
            print_summary(fixtures, list(calls), judgments, "gen", "judge")
        return buf.getvalue()

    def test_complete_run_prints_provisional_split_with_raw_counts(self):
        out = self._print([_scored("A", "overlap", "rag_on", True, on_yes=("no_fabrication",))])
        self.assertIn("PROVISIONAL", out)
        self.assertIn("not yet calibrated", out)
        self.assertIn("Group A overlap: comparisons=1", out)
        self.assertIn("no_fabrication yes rag_on=1 rag_off=0", out)
        self.assertIn("unknown overlap", out)
        self.assertNotIn("%", out)

    def test_incomplete_run_does_not_print_split(self):
        failed = [{"group": "A", "judge_failure": True, "error": "bad"}]
        self.assertNotIn("PROVISIONAL", self._print(failed))

    def test_old_format_results_load_as_unknown(self):
        results = {
            "calls": [
                {"fixture": "none_attribute", "run_index": 0, "rag_enabled": True, "group": "A",
                 "latency_seconds": 1.0, "prompt_tokens": None, "completion_tokens": None,
                 "explanation": "x"},
                {"fixture": "none_attribute", "run_index": 0, "rag_enabled": False, "group": "A",
                 "latency_seconds": 1.0, "prompt_tokens": None, "completion_tokens": None,
                 "explanation": "x"},
            ],
            "judgments": [_scored("A", None, "rag_on", True)],
            "judge_sources": {"none_attribute": {"sha256": "x", "text": "t"}},
        }
        tag_overlap(results["judgments"], results["calls"], {})
        self.assertEqual(results["judgments"][0]["overlap"], "unknown")
        split = tally_overlap_split(results["judgments"])
        self.assertEqual(split["unknown"], 1)
        out = self._print(results["judgments"], results["calls"])
        self.assertIn("unknown overlap (excluded from the cells above): 1", out)
        # print_summary also copes with judgments that never had the key.
        self._print([_scored("B", None, "tie", False)])
