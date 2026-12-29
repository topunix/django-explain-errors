"""Tests for what the judge is given about a real-world fixture and how its
verdicts are counted (evals/real_world/judging.py).

No network and no model: the source is made up and the judge is a mock.
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from evals.judge import QUESTION_KEYS
from evals.real_world import judging
from evals.real_world.frames import map_frames
from evals.real_world.judging import (
    CUT_MARKER,
    PACKAGE_CUT_NOTE,
    JudgeSourceError,
    comparison_source,
    judge_calls,
    judge_fixture,
    judge_segments,
    pair_contexts,
    tally,
)
from evals.real_world.loader import RealWorldFixture, diff_lines
from explain_errors.rag.retriever import format_chunks_for_prompt
from tests._eval_real_world_e2e_runner import judge_reply
from tests.test_eval_real_world import FIX_DIFF, FIXTURE, TRACEBACK, VIEWS

MODELS = """\
import functools

LIMIT = 3


def title(order):
    return order.name


class Order:
    status = "open"

    @property
    @functools.lru_cache(
        maxsize=1)
    def title(self):
        def clean(text):
            return text.strip()
        return clean(self.name)

    def total(self):
        return sum(self.lines)
"""


class JudgingTestCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.checkout = Path(tmp.name)
        self.write("src/shop/views.py", VIEWS)
        self.write("src/shop/models.py", MODELS)

    def write(self, path, text):
        path = self.checkout / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def fixture(self, *locations, frame=None, **changes):
        """A fixture with these expected fix locations, whose innermost project
        frame is in `frame`, "path:line", if given.
        """
        traceback = TRACEBACK
        if frame:
            path, _, line = frame.partition(":")
            traceback = TRACEBACK.replace('views.py", line 3', f'{path}", line {line}')
        values = {**FIXTURE, "traceback": traceback, "fix_diff": FIX_DIFF, **changes}
        if locations:
            values["expected_fix_locations"] = tuple(f"src/shop/{path}" for path in locations)
        return RealWorldFixture(**values)

    def segments(self, *locations, **changes):
        fixture = self.fixture(*locations, **changes)
        return judge_segments(fixture, self.checkout, map_frames(fixture, self.checkout))

    def labels(self, *locations, **changes):
        return [
            segment.label.partition("src/shop/")[2]
            for segment in self.segments(*locations, **changes)
        ]


class JudgeSegmentsTest(JudgingTestCase):

    def test_a_segment(self):
        [segment] = self.segments("views.py:latest_order")
        self.assertEqual(segment.label, "src/shop/views.py:1-3")
        self.assertEqual(segment.content, VIEWS.rstrip())
        self.assertEqual(segment.spans, ((str(self.checkout / "src/shop/views.py"), 1, 3),))

    def test_fix_locations_come_before_the_innermost_frame(self):
        for location, label in (
            ("models.py:Order.total", "models.py:21-22"),
            ("models.py:total", "models.py:21-22"),
            ("models.py:Order", "models.py:10-22"),
            # With its decorators.
            ("models.py:Order.title", "models.py:13-19"),
            # Of two, the one that has exactly this name.
            ("models.py:title", "models.py:6-7"),
            ("models.py", "models.py:1-22"),
        ):
            with self.subTest(location):
                self.assertEqual(self.labels(location), [label, "views.py:1-3"])

    def test_every_definition_of_an_ambiguous_name(self):
        self.write("src/shop/forms.py", "class A:\n    def clean(self): 1\nclass B:\n    def clean(self): 2\n")
        self.assertEqual(
            self.labels("forms.py:clean"), ["forms.py:2-2", "forms.py:4-4", "views.py:1-3"]
        )

    def test_a_template_is_shown_whole(self):
        self.write("src/shop/order.html", "<p>\n{{ order }}\n</p>\n")
        [template, _] = self.segments("order.html")
        self.assertEqual(template.label, "src/shop/order.html:1-3")
        self.assertEqual(template.content, "<p>\n{{ order }}\n</p>")

    def test_the_innermost_frame(self):
        for frame, label in (
            ("models.py:22", "models.py:21-22"),
            ("models.py:18", "models.py:17-18"),
            ("models.py:19", "models.py:13-19"),
            # In no function: the lines around it, as far as there are any.
            ("models.py:3", "models.py:1-13"),
            ("models.py:11", "models.py:1-21"),
        ):
            with self.subTest(frame):
                self.assertEqual(
                    self.labels("views.py:latest_order", frame=frame), ["views.py:1-3", label]
                )

    def test_a_frame_in_a_file_that_does_not_parse(self):
        self.write("src/shop/old.py", "print 'a'\n" * 30)
        self.assertEqual(
            self.labels("views.py:latest_order", frame="old.py:15"), ["views.py:1-3", "old.py:5-25"]
        )

    def test_no_usable_frame(self):
        for frame in ("models.py:300", "elsewhere.py:3"):
            with self.subTest(frame):
                self.assertEqual(self.labels("views.py:latest_order", frame=frame), ["views.py:1-3"])

    def test_nothing_is_shown_twice(self):
        self.assertEqual(
            self.labels("models.py:Order", "models.py:Order.total", frame="models.py:22"),
            ["models.py:10-22"],
        )

    def test_a_long_segment_is_cut(self):
        with patch.object(judging, "MAX_SEGMENT_CHARS", 60):
            [whole, _] = self.segments("models.py:Order")
        self.assertEqual(whole.content, 'class Order:\n    status = "open"\n\n    @property\n' + CUT_MARKER)
        self.assertEqual(whole.label, "src/shop/models.py:10-22")
        self.assertEqual(whole.spans[0][1:], (10, 22))

    def test_a_long_line_is_cut(self):
        self.write("src/shop/order.html", "x" * 100)
        with patch.object(judging, "MAX_SEGMENT_CHARS", 60):
            [template, _] = self.segments("order.html")
        self.assertEqual(template.content, "x" * 60 + "\n" + CUT_MARKER)

    def test_what_lies_within_a_cut_segment_is_shown(self):
        with patch.object(judging, "MAX_SEGMENT_CHARS", 60):
            self.assertEqual(
                self.labels("models.py:Order", frame="models.py:22"),
                ["models.py:10-22", "models.py:21-22"],
            )

    def test_the_source_is_redacted(self):
        self.write("src/shop/client.py", "def connect():\n    password = 'hunter2'\n    return 1\n")
        [segment, _] = self.segments("client.py:connect")
        self.assertEqual(segment.content, "def connect():\n    [REDACTED]\n    return 1")


class FixIsNotShownTest(JudgingTestCase):
    """Only what fix.diff was, never what it does."""

    LINE = "return render_empty_order_page(request)"

    def setUp(self):
        super().setUp()
        self.write("src/shop/empty.py", f"def empty(request):\n    {self.LINE}\n")

    def test_a_line_of_the_fix_in_the_source(self):
        with self.assertRaisesRegex(
            JudgeSourceError, r"^acme_no_orders: LEAK to the judge: return render_empty"
        ):
            self.segments("empty.py:empty")
        with self.assertRaises(JudgeSourceError):
            self.segments("views.py:latest_order", frame="empty.py:2")

    def test_a_line_of_the_fix_in_the_expected_cause(self):
        with self.assertRaises(JudgeSourceError):
            self.segments("views.py:latest_order", expected_cause=f"It should {self.LINE}")

    def test_a_realistic_line_may_be_shown(self):
        segments = self.segments("empty.py:empty", realistic_lines=(self.LINE,))
        self.assertIn(self.LINE, segments[0].content)

    def test_a_line_that_the_fix_only_moves_may_be_shown(self):
        diff = FIX_DIFF.replace("1,3 +1,5", "1,4 +1,5") + f"-    {self.LINE}\n"
        self.assertIn(self.LINE, diff_lines(diff)[1])
        self.assertEqual(self.labels("empty.py:empty", fix_diff=diff)[0], "empty.py:1-2")


def _chunk(path, start, end, text="# text"):
    return {"path": f"src/shop/{path}", "start_line": start, "end_line": end, "text": text}


class ComparisonSourceTest(JudgingTestCase):

    def shown(self, chunks, *locations, **changes):
        """The (label, content) of what the judge is shown, and what was added."""
        text, added = comparison_source(self.segments(*locations, **changes), chunks)
        parts = [part.partition("\n```\n") for part in text.split("### ")[1:]]
        return [
            (label.partition("src/shop/")[2], content.partition("\n```")[0])
            for label, _, content in parts
        ], added

    def labels_shown(self, *args, **changes):
        return [label for label, _ in self.shown(*args, **changes)[0]]

    def test_the_order_is_by_path_then_line(self):
        chunks = [
            _chunk("views.py", 10, 12), _chunk("models.py", 6, 7), _chunk("models.py", 30, 31),
            _chunk("models.py", 4, 25), _chunk("admin.py", 100, 101), _chunk("admin.py", 9, 9),
        ]
        locations = ("views.py:latest_order", "models.py:Order")
        labels = [
            "admin.py:9-9", "admin.py:100-101", "models.py:4-25", "models.py:6-7",
            "models.py:10-22", "models.py:30-31", "views.py:1-3", "views.py:10-12",
        ]
        self.assertEqual(self.labels_shown(chunks, *locations), labels)
        # Whatever the order they were retrieved in, and whoever had them.
        self.assertEqual(
            comparison_source(self.segments(*locations), chunks[::-1]),
            comparison_source(self.segments(*locations), chunks),
        )

    def test_what_was_added(self):
        shown, added = self.shown(
            [_chunk("models.py", 6, 7, "def title"), _chunk("admin.py", 9, 9)], "views.py:latest_order"
        )
        self.assertEqual(shown[1], ("models.py:6-7", "def title"))
        self.assertEqual(added, [["src/shop/admin.py", 9, 9], ["src/shop/models.py", 6, 7]])

    def test_nothing_to_add(self):
        shown, added = self.shown([], "views.py:latest_order", "models.py:Order")
        self.assertEqual([label for label, _ in shown], ["models.py:10-22", "views.py:1-3"])
        self.assertEqual(added, [])

    def test_a_chunk_that_both_prompts_carried(self):
        chunk = _chunk("models.py", 6, 7)
        _, added = self.shown([chunk, dict(chunk)], "views.py:latest_order")
        self.assertEqual(added, [["src/shop/models.py", 6, 7]])

    def test_a_chunk_within_a_whole_segment(self):
        chunks = [
            _chunk("models.py", 10, 22), _chunk("models.py", 21, 22), _chunk("models.py", 21, 23),
            _chunk("models.py", 9, 22), _chunk("admin.py", 21, 22),
        ]
        _, added = self.shown(chunks, "models.py:Order")
        self.assertEqual(
            added,
            [["src/shop/admin.py", 21, 22], ["src/shop/models.py", 9, 22], ["src/shop/models.py", 21, 23]],
        )

    def test_a_chunk_within_a_cut_segment(self):
        with patch.object(judging, "MAX_SEGMENT_CHARS", 60):
            _, added = self.shown([_chunk("models.py", 21, 22)], "models.py:Order")
        self.assertEqual(added, [["src/shop/models.py", 21, 22]])

    def test_a_cut_chunk_ends_with_the_marker(self):
        cut = _chunk("models.py", 6, 7, "def title(or" + PACKAGE_CUT_NOTE)
        shown, _ = self.shown([cut], "views.py:latest_order")
        self.assertEqual(shown[0], ("models.py:6-7", f"def title(or\n{CUT_MARKER}"))

    def test_the_longest_of_several_cuts(self):
        """One side can have had room for more of a chunk than the other."""
        texts = ["def" + PACKAGE_CUT_NOTE, "def title(or" + PACKAGE_CUT_NOTE, "def title(order): 1"]
        for given, shown_text in (
            (texts[:2], f"def title(or\n{CUT_MARKER}"), (texts, "def title(order): 1")
        ):
            for order in (given, given[::-1]):
                with self.subTest(order):
                    chunks = [_chunk("models.py", 6, 7, text) for text in order]
                    shown, added = self.shown(chunks, "views.py:latest_order")
                    self.assertEqual(shown[0], ("models.py:6-7", shown_text))
                    self.assertEqual(len(added), 1)

    def test_pieces_of_one_long_line_are_not_the_same_chunk(self):
        chunks = [_chunk("order.html", 1, 1, "x" * 5), _chunk("order.html", 1, 1, "x" * 3)]
        _, added = self.shown(chunks, "views.py:latest_order")
        self.assertEqual(added, [["src/shop/order.html", 1, 1]] * 2)

    def test_the_packages_note_of_a_cut(self):
        chunk = {"file_path": "a.py", "start_line": 1, "end_line": 1, "chunk_text": "x" * 100}
        self.assertTrue(format_chunks_for_prompt([chunk], 60).endswith(f"x{PACKAGE_CUT_NOTE}"))


def _call(run_index, rag_enabled, explanation="It is `None`.", chunk=None):
    call = {
        "fixture": FIXTURE["name"], "run_index": run_index, "rag_enabled": rag_enabled,
        "explanation": explanation, "generation_failed": explanation is None, "traceback": TRACEBACK,
    }
    if rag_enabled:
        call["retrieval"] = chunk and {"top_k": 1, "candidates": [chunk]}
    return call


class JudgeCallsTest(JudgingTestCase):

    def judge(self, fixture, calls, replies, **options):
        """The judgments, and the prompts that led to them. `replies` are what
        the judge answers, in order. `options` are for judge_calls().
        """
        client = MagicMock()
        client.chat.completions.create.side_effect = [
            MagicMock(
                choices=[MagicMock(message=MagicMock(content=reply), finish_reason="stop")],
                usage=MagicMock(prompt_tokens=200, completion_tokens=80),
            )
            for reply in replies
        ]
        segments = {
            fixture.name: judge_segments(fixture, self.checkout, map_frames(fixture, self.checkout))
        }
        with patch("evals.judge.get_judge_client", return_value=client), patch(
            "evals.judge.get_judge_model", return_value="m"
        ), patch("evals.judge._jitter_rng.uniform", return_value=0):
            texts, judgments = judge_calls(
                [fixture], calls, segments, concurrency=1, seed=7, **options
            )
        prompts = [
            call.kwargs["messages"][0]["content"]
            for call in client.chat.completions.create.call_args_list
        ]
        return texts, judgments, prompts

    def chunk(self, path, start, end):
        return {
            "file_path": str(self.checkout / path), "start_line": start, "end_line": end,
            "rank": 1, "survived_cut": True, "returned": True,
        }

    def test_the_prompt(self):
        fixture = self.fixture("views.py:latest_order", "models.py:Order.total")
        calls = [_call(0, False, "Without."), _call(0, True, "With.")]
        texts, _, [prompt] = self.judge(fixture, calls, [judge_reply()])
        self.assertIn(f"Cause: {fixture.expected_cause}\n", prompt)
        self.assertIn(
            "Where the fix belongs: src/shop/views.py:latest_order and "
            "src/shop/models.py:Order.total\n",
            prompt,
        )
        self.assertIn(f"### src/shop/views.py:1-3\n```\n{VIEWS}```\n\n### src/shop/models.py:21-22\n", prompt)
        self.assertIn(texts[fixture.name], prompt)
        for text in (TRACEBACK, "Without.", "With."):
            self.assertIn(text, prompt)

    def test_no_added_line_reaches_the_prompt_unless_realistic(self):
        realistic = "return render_empty_order_page(request)"
        self.write("src/shop/empty.py", f"def empty(request):\n    {realistic}\n")
        fixture = self.fixture(
            "views.py:latest_order", "empty.py:empty", realistic_lines=(realistic,)
        )
        _, _, [prompt] = self.judge(fixture, [_call(0, False), _call(0, True)], [judge_reply()])
        added, _ = diff_lines(fixture.fix_diff)
        self.assertEqual({line for line in added if line in prompt}, {realistic})
        self.assertNotIn(fixture.fix_diff, prompt)

    CONTEXT = [_chunk("views.py", 1, 3), _chunk("models.py", 6, 7, "def title(order): 1")]

    def calls_with_context(self, context=CONTEXT, runs=1):
        """Pairs of calls whose RAG-on prompt carried `context`."""
        chunk = self.chunk("src/shop/models.py", 6, 7)
        return [
            call for run_index in range(runs) for call in (
                _call(run_index, False), {**_call(run_index, True, chunk=chunk), "context": context}
            )
        ]

    def test_the_context_is_shown_the_same_whichever_side_is_a(self):
        calls = self.calls_with_context()
        [expected] = {
            section
            for rag_on_is_a in (True, False)
            for prompt in self.judge(
                self.fixture(), calls, [judge_reply()], contexts=pair_contexts(calls),
                positions={(FIXTURE["name"], 0): rag_on_is_a},
            )[2]
            for section in [
                prompt.partition("## Relevant project source\n\n")[2].partition("\n\n## Explanation A")[0]
            ]
        }
        self.assertEqual(
            expected,
            "### src/shop/models.py:6-7\n```\ndef title(order): 1\n```\n\n"
            f"### src/shop/views.py:1-3\n```\n{VIEWS}```",
        )

    def test_the_context_of_both_calls_of_a_pair(self):
        """As when two arms with retrieval are compared."""
        calls = self.calls_with_context(runs=2)
        calls[0]["context"] = [_chunk("admin.py", 1, 2), self.CONTEXT[1]]
        _, judgments, prompts = self.judge(
            self.fixture(), calls, [judge_reply()] * 2, contexts=pair_contexts(calls)
        )
        admin, models = ["src/shop/admin.py", 1, 2], ["src/shop/models.py", 6, 7]
        self.assertEqual([j["source_added"] for j in judgments], [[admin, models], [models]])
        self.assertEqual(["admin.py:1-2" in prompt for prompt in prompts], [True, False])

    def test_the_overlap_and_the_fixtures_source_are_without_the_context(self):
        calls = self.calls_with_context()
        texts, [judgment], _ = self.judge(
            self.fixture(), calls, [judge_reply()], contexts=pair_contexts(calls)
        )
        # The retrieved chunk is all of what was added.
        self.assertEqual(judgment["source_added"], [["src/shop/models.py", 6, 7]])
        self.assertEqual(judgment["overlap"], "no_overlap")
        before, [judgment], _ = self.judge(self.fixture(), calls, [judge_reply()])
        self.assertEqual(texts, before)
        self.assertEqual((judgment["source_added"], judgment["overlap"]), ([], "no_overlap"))

    def test_a_call_whose_retrieval_failed(self):
        calls = self.calls_with_context(context=[])
        texts, [judgment], [prompt] = self.judge(
            self.fixture(), calls, [judge_reply()], contexts=pair_contexts(calls)
        )
        self.assertEqual(judgment["source_added"], [])
        self.assertIn(texts[FIXTURE["name"]], prompt)

    def test_the_group(self):
        for fix_in_traceback, group in (
            (True, "fix_in_traceback"), (False, "fix_outside_traceback")
        ):
            fixture = self.fixture(fix_in_traceback=fix_in_traceback)
            self.assertEqual(judge_fixture(fixture).group, group)

    def test_the_tallies(self):
        calls = [
            call
            for run_index, (explanation, chunk) in enumerate((
                ("It is `None`.", self.chunk("src/shop/views.py", 3, 40)),
                ("It is `None`.", self.chunk("src/shop/views.py", 4, 40)),
                ("It is `None`.", None),  # retrieval failed
                ("It is `None`.", self.chunk("src/shop/models.py", 1, 3)),
                (None, self.chunk("src/shop/views.py", 1, 3)),
            ))
            for call in (_call(run_index, False), _call(run_index, True, explanation, chunk))
        ]
        # The first reply is empty, so it is asked for again.
        replies = ["", judge_reply("tie"), judge_reply("tie"), judge_reply("tie"), "not JSON"]
        _, judgments, prompts = self.judge(self.fixture(), calls, replies)
        self.assertEqual(len(prompts), 5)
        self.assertEqual(
            [judgment["overlap"] for judgment in judgments],
            ["overlap", "no_overlap", "unknown", "no_overlap", "overlap"],
        )
        self.assertEqual(judgments[4]["generation_failed_sides"], ["rag_on"])

        tallies = tally(judgments, calls)
        self.assertEqual(
            tallies["wins_by_group"],
            {
                "fix_in_traceback": {"rag_on": 0, "rag_off": 0, "tie": 3},
                "fix_outside_traceback": {"rag_on": 0, "rag_off": 0, "tie": 0},
                "overall": {"rag_on": 0, "rag_off": 0, "tie": 3},
            },
        )
        for key in ("question_yes_counts_by_group", "claim_counts_by_group"):
            self.assertEqual(tallies[key]["overall"], tallies[key]["fix_in_traceback"])
        questions = tallies["question_yes_counts_by_group"]["overall"]
        self.assertEqual(questions["rag_on"]["identifies_cause"], 3)
        self.assertEqual(
            questions["rag_on"]["fix_would_work"] + questions["rag_off"]["fix_would_work"], 3
        )
        self.assertEqual(sum(tallies["claim_counts_by_group"]["overall"].values()), 9)
        self.assertEqual(tallies["judge_failures"], 1)
        self.assertEqual(tallies["skipped_pairs"], 1)
        self.assertEqual(tallies["judge_retries"], 1)
        self.assertEqual(tallies["judge_in_flight_retries"], 0)
        self.assertEqual(tallies["generation"], {"failures": 1, "calls": 10})
        self.assertEqual(tallies["retrieval"], {"failures": 1, "calls": 5})
        split = tallies["overlap_split"]
        self.assertEqual(split["unknown"], 1)
        self.assertEqual(list(split["by_group"]), ["fix_in_traceback", "fix_outside_traceback"])
        cells = split["by_group"]["fix_in_traceback"]
        self.assertEqual(cells["overlap"]["comparisons"], 1)
        self.assertEqual(cells["no_overlap"]["comparisons"], 1)

    def test_overall_is_the_sum_of_the_groups(self):
        answers = {"claims": [{}], **dict.fromkeys(QUESTION_KEYS, True)}
        judgments = [
            {"group": group, "winner_side": side, "rag_on_is_a": True, "a": answers, "b": answers}
            for group, side in (
                ("fix_in_traceback", "rag_on"), ("fix_outside_traceback", "rag_off"),
                ("fix_outside_traceback", "rag_on"),
            )
        ]
        tallies = tally(judgments, [])
        self.assertEqual(tallies["wins_by_group"]["overall"], {"rag_on": 2, "rag_off": 1, "tie": 0})
        self.assertEqual(tallies["claim_counts_by_group"]["overall"], {"rag_on": 3, "rag_off": 3})


if __name__ == "__main__":
    unittest.main()
