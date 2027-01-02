"""Tests for the replay of recorded tracebacks (evals/real_world/).

No network and no model: the source repository is made up and created in a
temporary directory, and every client is a mock.
"""
import contextlib
import hashlib
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import override_settings

from evals.judge import build_judge_prompt
from evals.real_world import index as index_module
from evals.real_world import rejudge
from evals.real_world import run as run_module
from evals.real_world.frames import (
    check_lines,
    describe_frames,
    drifted_lines,
    map_frames,
)
from evals.real_world.index import IndexBuildError, get_index, index_settings
from evals.real_world.judging import judge_fixture
from evals.real_world.loader import RealWorldFixture, diff_lines
from evals.real_world.replay import (
    PIN_MAX_CHARS,
    build_exception,
    record_call,
    recorded_text,
)
from evals.run import _git_sha, comparison_overlap
from explain_errors.middleware import ExplainErrorsMiddleware
from explain_errors.rag.indexer import MAX_CHUNK_CHARS
from explain_errors.rag.retriever import build_query_text, extract_project_frames
from explain_errors.rag.store import VectorStore
from tests import test_eval_real_world
from tests._eval_real_world_e2e_runner import JUDGE_KEY, fake_client
from tests.test_eval_real_world import (
    DEBUG_PAGE_TRACEBACK,
    FIX_DIFF,
    FIXTURE,
    TRACEBACK,
    VIEWS,
    SourceRepositoryTestCase,
)
from tests.test_eval_run import requires_sqlite_vec

REPO_ROOT = Path(__file__).resolve().parent.parent

# Would leave a file behind if it were ever run.
TRAP = "open({!r}, 'w').close()\n"

ORDERS = """\
def titles(orders):
    return [title(order) for order in orders]


def title(order):
    return order.title.strip()
"""

# Two project frames, a frame in a function that is not named like one, and
# library frames from another machine.
LONG_TRACEBACK = """\
Traceback (most recent call last):
  File "/usr/lib/python3.8/contextlib.py", line 75, in inner
    return func(*args, **kwds)
  File "/v/lib/python3.8/site-packages/django/core/handlers/base.py", line 197, in _get_response
    response = wrapped_callback(request, *callback_args, **callback_kwargs)
  File "/srv/acme/src/shop/orders.py", line 2, in titles
    return [title(order) for order in orders]
  File "/srv/acme/src/shop/orders.py", line 2, in <listcomp>
    return [title(order) for order in orders]
  File "/srv/acme/src/shop/orders.py", line 6, in title
    return order.title.strip()
           ^^^^^^^^^^^^^^^^^
AttributeError: 'NoneType' object has no attribute 'title'
"""


class ReplayTestCase(SourceRepositoryTestCase):

    def setUp(self):
        super().setUp()
        self.trap = self.tmp / "ran"
        self.write("src/shop/orders.py", ORDERS)
        self.write("src/shop/models.py", TRAP.format(str(self.trap)) + "class Order:\n    pass\n")
        self.sha = self.commit()

    def fixture(self, traceback=TRACEBACK, **changes):
        values = {**FIXTURE, "traceback": traceback, "fix_diff": FIX_DIFF, **changes}
        return RealWorldFixture(**{**values, "repo_url": self.repo_url, "pre_fix_sha": self.sha})


class MapFramesTest(ReplayTestCase):

    def paths(self, *files):
        """What each of `files` maps to, and the candidates if it is ambiguous."""
        lines = "".join(f'  File "{file}", line 1, in f\n' for file in files)
        fixture = self.fixture("Traceback (most recent call last):\n" + lines + "ValueError\n")
        return [(path or candidates) for _, path, candidates in map_frames(fixture, self.fetch())]

    def test_the_longest_match_wins(self):
        self.write("src/shop/admin/views.py", "")
        self.write("src/shop/api/admin/views.py", "")
        self.sha = self.commit()
        self.assertEqual(
            self.paths(
                "/srv/acme/src/shop/views.py",
                "/srv/acme/src/shop/api/admin/views.py",
                "/v/site-packages/shop/admin/views.py",
                r"C:\acme\src\shop\admin\views.py",
                # Could be either.
                "/srv/admin/views.py",
                "/v/site-packages/django/contrib/admin/views.py",
                "/usr/lib/python3.8/admin/views.py",
                "<frozen importlib._bootstrap>",
            ),
            [
                "src/shop/views.py",
                "src/shop/api/admin/views.py",
                "src/shop/admin/views.py",
                "src/shop/admin/views.py",
                ["src/shop/admin/views.py", "src/shop/api/admin/views.py"],
                [], [], [],
            ],
        )

    def test_only_files_under_source_paths(self):
        self.write("docs/shop/conf.py", "")
        self.sha = self.commit()
        self.assertEqual(self.paths("/srv/acme/docs/shop/conf.py"), [[]])

    def test_an_ambiguous_frame_is_reported(self):
        self.write("src/shop/old/shop/views.py", VIEWS)
        self.sha = self.commit()
        checkout = self.fetch()
        mapped = map_frames(self.fixture(TRACEBACK.replace("acme/src/", "")), checkout)
        self.assertIsNone(mapped[-1].path)
        first, second, last = describe_frames(mapped, check_lines(mapped, checkout))
        self.assertEqual(
            first,
            "AMBIGUOUS /home/user/shop/views.py:3: "
            "could be src/shop/old/shop/views.py, src/shop/views.py",
        )
        self.assertTrue(second.startswith("UNCHECKED no frame is in the project"))
        self.assertTrue(last.startswith("0 of 2 frames are in the project"))

    def test_line_drift(self):
        traceback = LONG_TRACEBACK.replace(
            "line 6, in title\n    return order.title.strip()", "line 5, in title\n    return x"
        )
        checkout = self.fetch()
        checks = check_lines(map_frames(self.fixture(traceback), checkout), checkout)
        self.assertEqual([check.line for check in checks], [2, 2, 5])
        self.assertEqual(
            drifted_lines(checks), [("src/shop/orders.py", 5, "return x", "def title(order):")]
        )

    def test_a_line_past_the_end_of_the_file_has_drifted(self):
        checkout = self.fetch()
        fixture = self.fixture(TRACEBACK.replace("line 3", "line 300"))
        checks = check_lines(map_frames(fixture, checkout), checkout)
        self.assertEqual(
            drifted_lines(checks), [("src/shop/views.py", 300, "return order.title", "")]
        )


class BuildExceptionTest(ReplayTestCase):

    def build(self, traceback=LONG_TRACEBACK, **changes):
        fixture, checkout = self.fixture(traceback, **changes), self.fetch()
        return build_exception(fixture, map_frames(fixture, checkout), checkout), checkout

    def test_the_frames_are_the_recorded_ones(self):
        exception, checkout = self.build()
        orders = str(checkout / "src/shop/orders.py")
        self.assertEqual(
            [frame[:3] for frame in traceback.extract_tb(exception.__traceback__)],
            [
                ("/usr/lib/python3.8/contextlib.py", 75, "inner"),
                (
                    "/v/lib/python3.8/site-packages/django/core/handlers/base.py",
                    197,
                    "_get_response",
                ),
                (orders, 2, "titles"),
                (orders, 2, "<listcomp>"),
                (orders, 6, "title"),
            ],
        )

    def test_only_frames_in_the_checkout_are_project_frames(self):
        exception, checkout = self.build()
        with override_settings(**index_settings(self.fixture(), checkout, "unused")):
            frames = extract_project_frames(exception)
        self.assertEqual([frame.name for frame in frames], ["titles", "<listcomp>", "title"])
        # Which is what retrieval searches for.
        self.assertIn("return order.title.strip()", build_query_text(exception, frames[-1]))

    def test_the_class_name_and_message(self):
        for name, class_name, message in (
            ("AttributeError", "AttributeError", "a"),
            ("KeyError", "KeyError", "'a'"),
            ("Order.DoesNotExist", "DoesNotExist", ""),
        ):
            with self.subTest(name):
                exception, _ = self.build(expected_exception=name, exception_message=message)
                self.assertEqual(type(exception).__name__, class_name)
                self.assertEqual(str(exception), message)

    def test_a_frame_without_a_line_number(self):
        exception, _ = self.build(DEBUG_PAGE_TRACEBACK)
        frames = traceback.extract_tb(exception.__traceback__)
        self.assertEqual([frame.lineno for frame in frames], [3, 0, 9])


class RecordedTextTest(ReplayTestCase):
    """The traceback part of the prompt, which the package formats."""

    def format(self, text, limit=3000):
        from explain_errors.tracebacks import format_traceback

        fixture, checkout = self.fixture(text), self.fetch()
        mapped = map_frames(fixture, checkout)
        exception = build_exception(fixture, mapped, checkout)
        with recorded_text(fixture, mapped):
            return format_traceback(exception, limit)

    def test_a_short_traceback_is_unchanged(self):
        for text in (TRACEBACK, LONG_TRACEBACK):
            self.assertEqual(self.format(text), text)

    def test_only_the_last_of_chained_exceptions(self):
        # As for a live exception.
        self.assertEqual(self.format(test_eval_real_world.ScrubTracebackTest.CHAINED), TRACEBACK)

    def test_the_debug_page_keeps_its_ending(self):
        text = self.format(DEBUG_PAGE_TRACEBACK)
        self.assertTrue(text.endswith("\nException Type: ValueError at /orders/\nException Value: a\n"))

    def test_library_frames_of_the_other_machine_are_cut_first(self):
        text = self.format(LONG_TRACEBACK, len(LONG_TRACEBACK) - 1)
        self.assertIn("  ... 1 library frames omitted ...\n", text)
        self.assertNotIn("contextlib.py", text)
        self.assertIn("django/core/handlers/base.py", text)
        project = LONG_TRACEBACK.partition("**callback_kwargs)\n")[2]
        self.assertTrue(text.endswith(project))

    def test_windows_library_frames_are_cut_too(self):
        text = LONG_TRACEBACK.replace("/usr/lib/python3.8/", "C:\\Python38\\lib\\").replace(
            "/v/lib/python3.8/site-packages/django/core/", r"C:\v\Lib\site-packages\django\core" "\\"
        )
        self.assertIn("... 2 library frames omitted ...", self.format(text, 500))

    def test_a_project_that_was_installed_is_not_a_library(self):
        text = LONG_TRACEBACK.replace("/srv/acme/src/", "/v/lib/python3.8/site-packages/")
        formatted = self.format(text, len(text) - 200)
        self.assertIn("... 2 library frames omitted ...", formatted)
        self.assertEqual(formatted.count("/shop/orders.py"), 3)
        # Too short for the project's frames, of which none is left out.
        self.assertNotIn("omitted", self.format(text, 300))

    def test_the_tail_is_kept_when_the_project_frames_are_too_long(self):
        text = self.format(LONG_TRACEBACK, 100)
        self.assertEqual(text, "...(truncated)...\n" + LONG_TRACEBACK[-100:])


class ClientTestCase(ReplayTestCase):

    def setUp(self):
        super().setUp()
        settings = override_settings(DEBUG=True, EXPLAIN_ERRORS_PRINT_STDOUT=False)
        settings.enable()
        self.addCleanup(settings.disable)
        self.client = fake_client()
        for patcher in (
            patch("openai.OpenAI", return_value=self.client),
            patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get_index(self, **options):
        """get_index() for the fixture changed by `options`, and its output."""
        allow_cost = options.pop("allow_cost", False)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            info = get_index(self.fixture(**options), self.fetch(), allow_cost)
        return info, output.getvalue()

    def embedded(self):
        """Every text sent to be embedded so far."""
        return [
            text for call in self.client.embeddings.create.call_args_list
            for text in call.kwargs["input"]
        ]


class PromptTest(ClientTestCase):

    TRACEBACK = LONG_TRACEBACK.replace("'title'\n", "'title' password=hunter2\n")

    def call(self, rag_enabled=True, arm=None, **settings):
        """The prompt sent to the model, and the record of the call. In the arm that
        is without or with RAG, unless another is given.
        """
        arm = arm or ("a" if rag_enabled else "off")
        fixture = self.fixture(
            self.TRACEBACK,
            exception_message=FIXTURE["exception_message"] + " password=hunter2",
        )
        checkout = self.fetch()
        index_path = "unused"
        if rag_enabled:
            index_path = self.get_index()[0].path
        mapped = map_frames(fixture, checkout)
        with override_settings(
            EXPLAIN_ERRORS_RAG_ENABLED=rag_enabled,
            **{**index_settings(fixture, checkout, index_path), **settings},
        ):
            record = record_call(
                ExplainErrorsMiddleware(get_response=None), fixture, mapped, checkout,
                build_exception(fixture, mapped, checkout), arm, run_index=0,
            )
        [call] = self.client.chat.completions.create.call_args_list
        return call.kwargs["messages"][-1]["content"], record

    def test_without_rag(self):
        before = set(sys.modules)
        prompt, record = self.call(rag_enabled=False)
        sanitized = self.TRACEBACK.replace("password=hunter2", "[REDACTED]")
        intro = "Explain the following Django error in simple terms:\n\n"
        self.assertEqual(prompt, intro + sanitized)
        self.assertEqual(record["traceback"], sanitized)
        self.assertEqual(record["explanation"], "Mocked explanation.")
        self.assertEqual((record["prompt_tokens"], record["completion_tokens"]), (10, 5))
        self.assertFalse(record["generation_failed"])
        self.assertIsNone(record["generation_error"])
        self.assertGreaterEqual(record["latency_seconds"], 0)
        self.assertNotIn("retrieval", record)
        self.assertNotIn("context", record)
        self.assert_nothing_ran(before)

    @requires_sqlite_vec
    def test_with_rag(self):
        before = set(sys.modules)
        prompt, record = self.call(rag_enabled=True)
        traceback, _, source = prompt.partition("\n\nRelevant project source:\n\n")
        self.assertTrue(traceback.endswith(record["traceback"]))
        checkout = self.fetch()
        self.assertIn(f"--- {checkout / 'src/shop/views.py'}:1-3 ---\n{VIEWS.rstrip()}", source)
        self.assertNotIn("hunter2", prompt)
        returned = [c for c in record["retrieval"]["candidates"] if c["returned"]]
        self.assertEqual(len(returned), 3)
        # The query: the recorded error, and the source around the last frame.
        query = self.embedded()[-1]
        self.assertTrue(query.startswith("AttributeError: 'NoneType' object has no"), query)
        self.assertIn("def title(order):\n    return order.title.strip()", query)
        self.assertNotIn("hunter2", query)
        self.assert_nothing_ran(before)

    def rendered(self, context):
        """The prompt's source section, had it been made of `context`."""
        checkout = self.fetch()
        return "\n\n".join(
            f"--- {checkout / chunk['path']}:{chunk['start_line']}-{chunk['end_line']} ---\n"
            f"{chunk['text']}"
            for chunk in context
        )

    @requires_sqlite_vec
    def test_the_context_is_what_the_prompt_carried(self):
        prompt, record = self.call(rag_enabled=True)
        source = prompt.partition("\n\nRelevant project source:\n\n")[2]
        self.assertEqual(self.rendered(record["context"]), source)
        returned = [c for c in record["retrieval"]["candidates"] if c["returned"]]
        self.assertEqual(
            [
                (str(self.fetch() / chunk["path"]), chunk["start_line"], chunk["end_line"])
                for chunk in record["context"]
            ],
            [(c["file_path"], c["start_line"], c["end_line"]) for c in returned],
        )
        self.assertIn(
            {"path": "src/shop/views.py", "start_line": 1, "end_line": 3, "text": VIEWS.rstrip()},
            record["context"],
        )

    @requires_sqlite_vec
    def test_the_context_when_the_prompt_is_cut(self):
        _, whole = self.call(rag_enabled=True)
        first, second, third = whole["context"]
        heading = "Relevant project source:\n\n"
        before_second = len(heading + self.rendered([first, {**second, "text": ""}]))
        note = "\n...(truncated)..."
        for budget, context in (
            # In the second chunk, and at each of its ends.
            (before_second + 5, [first, {**second, "text": second["text"][:5] + note}]),
            (before_second + 1, [first, {**second, "text": second["text"][:1] + note}]),
            (before_second, [first]),
            (before_second + len(second["text"]), [first, second]),
            # In the third one's header.
            (before_second + len(second["text"]) + 6, [first, second]),
            (3, []),
            (0, []),
        ):
            with self.subTest(budget):
                self.client.chat.completions.create.reset_mock()
                prompt, record = self.call(
                    rag_enabled=True,
                    EXPLAIN_ERRORS_RAG_MAX_PROMPT_CHARS=len(whole["traceback"]) + budget,
                )
                self.assertEqual(record["context"], context)
                self.assertIn(self.rendered(context), prompt)
                self.assertNotIn(third["text"], prompt)

    def test_the_context_when_nothing_was_retrieved(self):
        for retrieved in ({"side_effect": RuntimeError("no luck")}, {"return_value": []}):
            with self.subTest(retrieved), patch(
                "explain_errors.middleware.retrieve_chunks", **retrieved
            ), patch.object(self, "get_index", return_value=[SimpleNamespace(path="unused")]):
                self.client.chat.completions.create.reset_mock()
                prompt, record = self.call(rag_enabled=True)
                self.assertEqual(record["context"], [])
                self.assertTrue(prompt.endswith(record["traceback"]))

    def call_arms(self, *arms, **settings):
        """The call() of each of `arms`."""
        for arm in arms:
            self.client.chat.completions.create.reset_mock()
            yield self.call(arm=arm, **settings)

    def assert_pinned_first(self, arm, pins):
        """The prompt of `arm` is that of arm a with `pins` first, as [path, start,
        end], and without the one chunk of arm a that has a line of them.
        """
        (rag_prompt, rag), (prompt, record) = self.call_arms("a", arm)
        self.assertEqual(record["pinned"], pins)
        spans = [
            [chunk["path"], chunk["start_line"], chunk["end_line"]] for chunk in record["context"]
        ]
        self.assertEqual(spans[:len(pins)], pins)
        kept = record["context"][len(pins):]
        [dropped] = [chunk for chunk in rag["context"] if chunk not in kept]
        self.assertEqual(kept, [chunk for chunk in rag["context"] if chunk != dropped])
        self.assertTrue(any(
            dropped["path"] == path and dropped["start_line"] <= end and start <= dropped["end_line"]
            for path, start, end in pins
        ))
        before_source = rag_prompt.partition(self.rendered(rag["context"]))[0]
        self.assertTrue(before_source.endswith("\n\nRelevant project source:\n\n"))
        self.assertEqual(prompt, before_source + self.rendered(record["context"]))
        self.assertEqual(record["retrieval"], rag["retrieval"])
        self.assertEqual(record["traceback"], rag["traceback"])

    @requires_sqlite_vec
    def test_the_innermost_frame_pinned(self):
        self.TRACEBACK = TRACEBACK
        self.assert_pinned_first("c1", [["src/shop/views.py", 1, 3]])

    @requires_sqlite_vec
    def test_every_frame_pinned(self):
        # Two of the three frames are in one function.
        self.assert_pinned_first(
            "c2", [["src/shop/orders.py", 5, 6], ["src/shop/orders.py", 1, 2]]
        )

    # The pins of arm c2, as text of the prompt.
    TITLE_PIN = "def title(order):\n    return order.title.strip()"
    TITLES_PIN = "def titles(orders):\n    return [title(order) for order in orders]"

    def retrieving(self, *chunks):
        """While active, `chunks` are what the package retrieves, as (path, start_line,
        text), and there is no index.
        """
        chunks = [
            {
                "file_path": str(self.fetch() / path), "start_line": start,
                "end_line": start + text.count("\n"), "chunk_text": text,
            }
            for path, start, text in chunks
        ]
        return self.without_index(return_value=chunks)

    @contextlib.contextmanager
    def without_index(self, **retrieval):
        with patch(
            "explain_errors.middleware.retrieve_chunks", **retrieval
        ) as retrieve, patch.object(
            self, "get_index", return_value=[SimpleNamespace(path="unused")]
        ):
            yield retrieve

    def pins_section(self):
        """What both pins of arm c2 are in the prompt, and how it begins."""
        return "Relevant project source:\n\n" + self.rendered([
            {"path": "src/shop/orders.py", "start_line": 5, "end_line": 6, "text": self.TITLE_PIN},
            {"path": "src/shop/orders.py", "start_line": 1, "end_line": 2, "text": self.TITLES_PIN},
        ])

    def source_section(self, prompt, record):
        """What `prompt` has after the traceback."""
        before, traceback, section = prompt.partition(record["traceback"])
        self.assertTrue(before and traceback)
        return section

    def test_the_retrieved_chunks_keep_the_room_of_arm_a(self):
        heading = "\n\nRelevant project source:\n\n"
        with self.retrieving(
            ("src/shop/views.py", 1, "x = 1\ny = 2"), ("src/shop/models.py", 1, "z = 3\n" * 50)
        ):
            [(_, whole)] = self.call_arms("a")
            # The budget starts at the heading, without the blank line before it.
            first, both = (
                len(heading) - 2 + len(self.rendered(whole["context"][:count])) for count in (1, 2)
            )
            # Not cut, cut in the second chunk's text, in its header, after the first
            # chunk, in that one's header, and one character after the heading.
            for budget in (6000, both - 20, first + 10, first, 40, 27):
                with self.subTest(budget):
                    (rag_prompt, rag), (prompt, record) = self.call_arms(
                        "a", "c2",
                        EXPLAIN_ERRORS_RAG_MAX_PROMPT_CHARS=len(whole["traceback"]) + budget,
                    )
                    retrieved = self.source_section(rag_prompt, rag)
                    self.assertTrue(retrieved.startswith(heading))
                    self.assertEqual(
                        self.source_section(prompt, record),
                        f"\n\n{self.pins_section()}\n\n{retrieved[len(heading):]}",
                    )
                    self.assertEqual(record["context"][2:], rag["context"])

    def test_the_pins_when_the_retrieved_chunks_have_no_room(self):
        with self.retrieving(("src/shop/views.py", 1, "x = 1")):
            [(_, whole)] = self.call_arms("c2")
            self.assertEqual(len(whole["context"]), 3)
            # The traceback takes up everything, or leaves less than the heading.
            for budget in (-100, 0, 1, 25, 26):
                with self.subTest(budget):
                    [(prompt, record)] = self.call_arms(
                        "c2", EXPLAIN_ERRORS_RAG_MAX_PROMPT_CHARS=len(whole["traceback"]) + budget
                    )
                    self.assertEqual(
                        self.source_section(prompt, record), f"\n\n{self.pins_section()}"
                    )
                    self.assertEqual(record["context"], whole["context"][:2])

    def test_pins_are_cut_at_their_allowance(self):
        note = "\n...(truncated)..."
        section = self.pins_section()
        first_end = section.index(self.TITLE_PIN) + len(self.TITLE_PIN)
        second = section.index(self.TITLES_PIN)
        with self.retrieving(
            # Shares a line with the second pin.
            ("src/shop/orders.py", 2, "    return [title(order) for order in orders]"),
            ("src/shop/views.py", 1, "x = 1"),
        ):
            [(_, whole)] = self.call_arms("c2")
            title, titles, retrieved = whole["context"]
            for allowance, pins in (
                (len(section), [title, titles]),
                (second + 5, [title, {**titles, "text": "def t" + note}]),
                # In the header of the second pin, right after the first, and in it.
                (second - 5, [title]),
                (first_end, [title]),
                (first_end - 3, [{**title, "text": self.TITLE_PIN[:-3] + note}]),
            ):
                with self.subTest(allowance), patch(
                    "evals.real_world.replay.PIN_MAX_CHARS", allowance
                ):
                    [(prompt, record)] = self.call_arms("c2")
                    cut = section[:allowance] + (note if allowance < len(section) else "")
                    self.assertEqual(
                        self.source_section(prompt, record),
                        f"\n\n{cut}\n\n{self.rendered([retrieved])}",
                    )
                    # In the order of the prompt. The chunk that shares a line with a pin
                    # is left out whether or not that pin fit.
                    self.assertEqual(record["context"], [*pins, retrieved])
                    self.assertEqual(
                        record["pinned"],
                        [["src/shop/orders.py", 5, 6], ["src/shop/orders.py", 1, 2]],
                    )

    def test_pins_that_do_not_fit_are_left_out_of_the_prompt(self):
        allowance = len("Relevant project source:\n\n") + 20
        with self.retrieving(), patch("evals.real_world.replay.PIN_MAX_CHARS", allowance):
            [(prompt, record)] = self.call_arms("c2")
        self.assertNotIn(self.TITLE_PIN, prompt)
        self.assertNotIn(self.TITLES_PIN, prompt)
        self.assertEqual((record["context"], len(record["pinned"])), ([], 2))

    def test_the_allowance(self):
        self.assertEqual(PIN_MAX_CHARS, 6000)

    def test_the_pins_alone_when_nothing_was_retrieved(self):
        for retrieval in ({"side_effect": RuntimeError("no luck")}, {"return_value": []}):
            with self.subTest(retrieval), self.without_index(**retrieval), patch(
                "evals.real_world.replay.logger"
            ):
                [(prompt, record)] = self.call_arms("c2")
                self.assertEqual(
                    self.source_section(prompt, record), f"\n\n{self.pins_section()}"
                )
                self.assertEqual(
                    [chunk["text"] for chunk in record["context"]],
                    [self.TITLE_PIN, self.TITLES_PIN],
                )

    def test_the_pins_are_kept_when_retrieval_fails(self):
        with patch(
            "explain_errors.middleware.retrieve_chunks", side_effect=RuntimeError("no luck")
        ), patch.object(self, "get_index", return_value=[SimpleNamespace(path="unused")]):
            with self.assertLogs("evals.real_world.replay", "WARNING") as logs:
                [(prompt, record)] = self.call_arms("c1")
        self.assertIn("no luck", logs.output[0])
        self.assertEqual(record["pinned"], [["src/shop/orders.py", 5, 6]])
        self.assertEqual(record["context"], [{
            "path": "src/shop/orders.py", "start_line": 5, "end_line": 6,
            "text": "def title(order):\n    return order.title.strip()",
        }])
        self.assertTrue(prompt.endswith(self.rendered(record["context"])))
        self.assertIsNone(record["retrieval"])

    @requires_sqlite_vec
    def test_nothing_to_pin(self):
        self.TRACEBACK = LONG_TRACEBACK.replace("line 6, in title", "line 600, in title")
        (rag_prompt, rag), (prompt, record) = self.call_arms("a", "c1")
        self.assertEqual(prompt, rag_prompt)
        self.assertEqual((record["pinned"], record["context"]), ([], rag["context"]))

    def call_without_retrieval(self, *arms, **settings):
        """The call() of each of `arms`, which are to retrieve nothing."""
        with self.without_index() as retrieve:
            calls = list(self.call_arms(*arms, **settings))
        retrieve.assert_not_called()
        # Nothing was embedded, and nothing else was asked of the API.
        self.assertEqual(
            {name for name, *_ in self.client.method_calls}, {"chat.completions.create"}
        )
        return calls

    def test_the_pins_alone_in_an_arm_that_does_not_retrieve(self):
        [(off_prompt, _), (b1_prompt, b1), (b2_prompt, b2)] = self.call_without_retrieval(
            "off", "b1", "b2"
        )
        both = self.pins_section()
        innermost = both.partition(f"{self.TITLE_PIN}\n\n")[0] + self.TITLE_PIN
        self.assertEqual(b1_prompt, f"{off_prompt}\n\n{innermost}")
        self.assertEqual(b2_prompt, f"{off_prompt}\n\n{both}")
        self.assertEqual([chunk["text"] for chunk in b1["context"]], [self.TITLE_PIN])
        self.assertEqual(
            [chunk["text"] for chunk in b2["context"]], [self.TITLE_PIN, self.TITLES_PIN]
        )
        # As in the arm with the same pins, had that one retrieved nothing.
        with self.retrieving():
            twins = [prompt for prompt, _ in self.call_arms("c1", "c2")]
        self.assertEqual([b1_prompt, b2_prompt], twins)

    def test_the_cut_in_an_arm_that_does_not_retrieve(self):
        section = self.pins_section()
        title = section.index(self.TITLE_PIN)
        for arm, allowance, texts in (
            ("b1", title + 5, [self.TITLE_PIN[:5]]),
            ("b2", title + 5, [self.TITLE_PIN[:5]]),
            ("b2", section.index(self.TITLES_PIN) + 5, [self.TITLE_PIN, self.TITLES_PIN[:5]]),
        ):
            with self.subTest(arm, allowance=allowance), patch(
                "evals.real_world.replay.PIN_MAX_CHARS", allowance
            ):
                # The budget for retrieved chunks has no say in it.
                [(prompt, record)] = self.call_without_retrieval(
                    arm, EXPLAIN_ERRORS_RAG_MAX_PROMPT_CHARS=0
                )
                note = "\n...(truncated)..."
                self.assertEqual(
                    self.source_section(prompt, record), f"\n\n{section[:allowance]}{note}"
                )
                self.assertEqual(
                    [chunk["text"] for chunk in record["context"]], [*texts[:-1], texts[-1] + note]
                )

    def test_nothing_to_pin_in_an_arm_that_does_not_retrieve(self):
        for what, traceback, arms in (
            ("no usable line", LONG_TRACEBACK.replace("line 6, in title", "line 600, in title"),
             ["b1"]),
            ("no project frame", LONG_TRACEBACK.replace("/srv/acme/src/shop/", "/elsewhere/"),
             ["b1", "b2"]),
        ):
            with self.subTest(what):
                self.TRACEBACK = traceback
                (off_prompt, _), *calls = self.call_without_retrieval("off", *arms)
                for prompt, record in calls:
                    self.assertEqual(prompt, off_prompt)
                    self.assertEqual((record["pinned"], record["context"]), ([], []))

    @requires_sqlite_vec
    def test_the_arm_of_a_call(self):
        records = [record for _, record in self.call_arms("off", "a", "c1", "c2")]
        self.assertEqual(
            [(r["arm"], r["rag_enabled"], "context" in r, "pinned" in r) for r in records],
            [
                ("off", False, False, False), ("a", True, True, False),
                ("c1", True, True, True), ("c2", True, True, True),
            ],
        )

    def test_the_record_of_an_arm_that_does_not_retrieve(self):
        title, titles = ["src/shop/orders.py", 5, 6], ["src/shop/orders.py", 1, 2]
        records = [record for _, record in self.call_without_retrieval("b1", "b2")]
        for record, arm, pins in zip(records, ("b1", "b2"), ([title], [title, titles])):
            with self.subTest(arm):
                self.assertEqual(record["arm"], arm)
                self.assertIs(record["rag_enabled"], True)
                self.assertIsNone(record["retrieval"])
                self.assertEqual(record["pinned"], pins)
                self.assertEqual(
                    [[c["path"], c["start_line"], c["end_line"]] for c in record["context"]], pins
                )
                self.assertFalse(record["generation_failed"])

    def test_a_failed_generation(self):
        self.client.chat.completions.create.side_effect = RuntimeError("no luck")
        with contextlib.redirect_stdout(io.StringIO()):
            _, record = self.call(rag_enabled=False)
        self.assertIsNone(record["explanation"])
        self.assertTrue(record["generation_failed"])
        self.assertEqual(record["generation_error"], "no luck")

    def test_the_package_is_left_as_it_was(self):
        self.call(rag_enabled=False)
        self.assertIs(sys.modules["explain_errors.tracebacks"].traceback, traceback)

    def assert_nothing_ran(self, before):
        self.assertFalse(self.trap.exists())
        for name in set(sys.modules) - before:
            file = getattr(sys.modules[name], "__file__", None) or ""
            self.assertFalse(file.startswith(str(self.tmp)), name)
        self.assertFalse([path for path in sys.path if path.startswith(str(self.tmp))])


@requires_sqlite_vec
class IndexTest(ClientTestCase):

    def test_what_is_indexed(self):
        for path in (
            "tests/a.py", "test/a.py", "migrations/a.py", "locale/a.txt", "static/a.txt", "notes.txt",
            "logo.svg",
        ):
            self.write(f"src/shop/{path}", f"x = {path!r}\n")
        self.write("docs/a.txt", "outside source_paths")
        self.sha = self.commit()
        info, output = self.get_index(index_exclude=("src/shop/no*.txt",))
        self.assertEqual((info.files, info.chunks, info.reused), (3, 4, False))
        self.assertEqual(
            sorted(self.embedded()),
            sorted([VIEWS.rstrip(), *ORDERS.rstrip().split("\n\n\n"), "class Order:\n    pass"]),
        )
        self.assertRegex(output, r"^acme_no_orders: indexing 3 files, 4 chunks, estimated cost \$0\.0")
        self.assertEqual(self.get_index(index_exclude_dirs=("test",))[0].files, 3 + 5)

    def test_a_second_call_reuses_the_index(self):
        first, _ = self.get_index()
        self.assertTrue(first.path.is_file())
        self.assertIn(self.checkouts_dir, first.path.parents)
        self.client.embeddings.create.reset_mock()
        second, output = self.get_index()
        self.assertEqual(second, first._replace(reused=True))
        self.assertIn("reusing", output)
        self.client.embeddings.create.assert_not_called()

    def test_what_rebuilds_the_index(self):
        first, _ = self.get_index()
        paths = {first.path}
        for changes, settings in (
            ({"index_exclude": ("src/shop/models.py",)}, {}),
            ({"index_exclude_dirs": ("static",)}, {}),
            ({"source_paths": ("src",)}, {}),
            ({}, {"EXPLAIN_ERRORS_RAG_EMBED_MODEL": "text-embedding-3-large"}),
            # Stands in for a change to the package's sanitizing or chunking.
            ({}, {"EXPLAIN_ERRORS_REDACT_PATTERNS": ["strip"]}),
        ):
            with self.subTest(changes=changes, settings=settings), override_settings(**settings):
                info, _ = self.get_index(**changes)
                self.assertFalse(info.reused)
                self.assertNotIn(info.path, paths)
                paths.add(info.path)

    def test_the_cost_cap(self):
        with patch.object(index_module, "MAX_INDEX_COST", 1e-9):
            with self.assertRaisesRegex(IndexBuildError, "acme_no_orders: .* cost"):
                self.get_index()
            self.client.embeddings.create.assert_not_called()
            info, _ = self.get_index(allow_cost=True)
            self.assertTrue(info.path.is_file())
            # Already paid for.
            self.assertTrue(self.get_index()[0].reused)

    def test_the_estimate(self):
        size = sum(map(len, [VIEWS.rstrip(), *ORDERS.rstrip().split("\n\n\n"), "class Order:\n    pass"]))
        for model, price in (("text-embedding-3-small", 0.02), ("unknown", 0.13)):
            with self.subTest(model), override_settings(EXPLAIN_ERRORS_RAG_EMBED_MODEL=model):
                self.assertAlmostEqual(self.get_index()[0].cost, size / 3 / 1e6 * price, places=12)

    def test_the_chunks_are_the_stored_rows(self):
        body = "".join(f"    field_{n} = {'x' * 60!r}\n" for n in range(300))
        self.write(
            "src/shop/big.py", f"class Big:\n{body}    password = 'hunter2'\n\n\ndef small():\n    pass\n"
        )
        self.sha = self.commit()
        with patch.object(index_module, "_chunks", wraps=index_module._chunks) as counted:
            info, _ = self.get_index()
        [files] = counted.call_args.args
        chunks = index_module._chunks(files)
        with VectorStore(str(info.path)) as store:
            stored = store.query([0.1, 0.2, 0.3], len(chunks) + 1)
        self.assertCountEqual(
            chunks,
            [(r["file_path"], r["start_line"], r["end_line"], r["chunk_text"]) for r in stored],
        )
        self.assertEqual(info.chunks, len(stored))
        self.assertGreater(sum(path.endswith("/big.py") for path, *_ in chunks), 2)
        self.assertLessEqual(max(len(text) for *_, text in chunks), MAX_CHUNK_CHARS)
        self.assertNotIn("hunter2", str(chunks))

    def test_local_embeddings_cost_nothing(self):
        with override_settings(EXPLAIN_ERRORS_RAG_EMBED_BACKEND="local"), patch.object(
            index_module, "MAX_INDEX_COST", 0
        ), patch.object(index_module, "build_index") as build:
            info, output = self.get_index()
        build.assert_called_once_with()
        self.assertEqual(info.cost, 0)
        self.assertIn("estimated cost $0.0000", output)

    def test_nothing_to_index(self):
        with self.assertRaisesRegex(IndexBuildError, "nothing to index"):
            self.get_index(index_exclude=("*",))

    def test_a_failed_embedding_call(self):
        import openai

        self.client.embeddings.create.side_effect = openai.OpenAIError("too many tokens")
        with self.assertRaisesRegex(IndexBuildError, "acme_no_orders: .*too many tokens"):
            self.get_index()
        self.client.embeddings.create.side_effect = None


def _rate_limit_error(code="rate_limit_exceeded"):
    """The openai SDK's RateLimitError without its httpx request and response
    (which httpx package openai imports varies by openai version).
    """
    import openai

    error = openai.RateLimitError.__new__(openai.RateLimitError)
    error.args = ("slow down",)
    error.code = code
    return error


class IndexRetryTest(ReplayTestCase):
    """build_index() is a mock, so these run without sqlite-vec."""

    def setUp(self):
        super().setUp()
        self.sleeps = []
        self.output = io.StringIO()

    def build(self, *errors):
        """get_index() where build_index() raises each of `errors` in turn."""
        with patch.object(index_module, "build_index", side_effect=[*errors, None]) as build:
            self.build_index = build
            with contextlib.redirect_stdout(self.output):
                return get_index(self.fixture(), self.fetch(), sleep=self.sleeps.append)

    def waits_printed(self):
        return [line for line in self.output.getvalue().splitlines() if "rate limited" in line]

    def test_a_later_attempt_succeeds(self):
        info = self.build(_rate_limit_error(), _rate_limit_error())
        self.assertFalse(info.reused)
        self.assertEqual(self.build_index.call_count, 3)
        self.assertEqual(self.sleeps, [60, 60])
        self.assertEqual(
            self.waits_printed(),
            [
                "acme_no_orders: rate limited on attempt 1 of 5, waiting 60 seconds",
                "acme_no_orders: rate limited on attempt 2 of 5, waiting 60 seconds",
            ],
        )

    def test_rate_limited_on_every_attempt(self):
        with self.assertRaisesRegex(IndexBuildError, "acme_no_orders: embedding failed: slow down"):
            self.build(*[_rate_limit_error() for _ in range(5)])
        self.assertEqual(self.build_index.call_count, 5)
        self.assertEqual(self.sleeps, [60] * 4)
        self.assertEqual(len(self.waits_printed()), 4)

    def test_errors_raised_at_once(self):
        import openai

        for error in (_rate_limit_error("insufficient_quota"), openai.OpenAIError("too many tokens")):
            with self.subTest(error=error):
                with self.assertRaisesRegex(IndexBuildError, "embedding failed"):
                    self.build(error)
                self.assertEqual(self.build_index.call_count, 1)
                self.assertEqual(self.sleeps, [])
                self.assertEqual(self.waits_printed(), [])

    def test_the_out_of_quota_error_the_sdk_makes(self):
        """The real client, so that a change to where it puts the code shows."""
        import openai

        try:
            import httpx2 as httpx
        except ImportError:
            import httpx

        response = httpx.Response(
            429, json={"error": {"message": "no quota", "code": "insufficient_quota"}},
            request=httpx.Request("POST", "https://embed.invalid/embeddings"),
        )
        error = openai.OpenAI(api_key="test-key")._make_status_error_from_response(response)

        with self.assertRaises(IndexBuildError):
            self.build(error)
        self.assertEqual(self.sleeps, [])


@requires_sqlite_vec
class IndexFailedAttemptTest(ClientTestCase):
    """An index file at the fixture's index path is reused without rebuilding, so
    a failed attempt must leave none. The package's own build_index() runs here.
    """

    def index_files(self):
        return list((self.checkouts_dir / index_module.INDEXES_DIRNAME).iterdir())

    def test_no_file_is_left(self):
        embed = self.client.embeddings.create.side_effect
        files_at_each_wait = []

        def limited_after_the_first_batch(model, input):
            if self.client.embeddings.create.call_count > 1:
                raise _rate_limit_error()
            return embed(model=model, input=input)

        self.client.embeddings.create.side_effect = limited_after_the_first_batch
        with patch("explain_errors.rag.indexer.EMBED_BATCH_SIZE", 1), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(IndexBuildError, "slow down"):
            get_index(
                self.fixture(), self.fetch(),
                sleep=lambda seconds: files_at_each_wait.append(self.index_files()),
            )
        self.assertEqual(files_at_each_wait, [[]] * 4)
        self.assertEqual(self.index_files(), [])

    def test_the_attempt_after_a_failed_one_builds_the_index(self):
        embed = self.client.embeddings.create.side_effect
        errors = [_rate_limit_error()]

        def limited_once(model, input):
            if errors:
                raise errors.pop()
            return embed(model=model, input=input)

        self.client.embeddings.create.side_effect = limited_once
        with contextlib.redirect_stdout(io.StringIO()):
            info = get_index(self.fixture(), self.fetch(), sleep=lambda seconds: None)
        self.assertEqual(self.index_files(), [info.path])


class ArmsOptionTest(unittest.TestCase):

    def parse(self, *argv):
        return run_module._parse_args(argv)[1].arms

    def assert_usage_error(self, message, *argv):
        output = io.StringIO()
        with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(output):
            self.parse(*argv)
        self.assertEqual(raised.exception.code, 2)
        self.assertIn(message, output.getvalue())

    def test_the_order_is_kept(self):
        self.assertEqual(self.parse(), ("off", "a"))
        self.assertEqual(self.parse("--no-judge", "--arms", "c2,off,c1"), ("c2", "off", "c1"))
        self.assertEqual(self.parse("--arms", "c1,b2,b1"), ("c1", "b2", "b1"))

    def test_errors(self):
        for value, message in (
            ("a,b", "no arm named 'b'. The arms are off, a, b1, b2, c1, c2"),
            ("a, c1", "no arm named ' c1'"),
            ("", "no arm named ''"),
            ("a,c1,a", "an arm is listed twice in 'a,c1,a'"),
        ):
            with self.subTest(value):
                self.assert_usage_error(message, "--arms", value)
        self.assert_usage_error("--arms needs two arms or more to compare", "--arms", "a")
        self.assertEqual(self.parse("--arms", "a", "--no-judge"), ("a",))
        self.assert_usage_error(
            "--rejudge cannot be combined with --arms", "--rejudge", "x.json", "--arms", "off,a"
        )


class RunTestCase(ReplayTestCase):
    """Runs the entry point, in a process of its own: it sets up Django itself."""

    def setUp(self):
        super().setUp()
        self.fixtures_dir = self.tmp / "fixtures"
        self.fixtures_dir.mkdir()
        # The loader only accepts GitHub URLs, so git is told where this one is.
        self.gitconfig = self.tmp / "gitconfig"
        self.gitconfig.write_text(
            f'[url "{self.repo_url}"]\n\tinsteadOf = {FIXTURE["repo_url"]}\n', encoding="utf-8"
        )

    def write_fixture(self, **changes):
        values = {**FIXTURE, "pre_fix_sha": self.sha, **changes}
        directory = self.fixtures_dir / values["name"]
        directory.mkdir()
        (directory / "fixture.json").write_text(json.dumps(values), encoding="utf-8")
        (directory / "traceback.txt").write_text(TRACEBACK, encoding="utf-8")
        (directory / "fix.diff").write_text(FIX_DIFF, encoding="utf-8")

    def run_main(self, *options, **variables):
        """Run it with the judge's variables set, changed by `variables`. Those
        that are None are not set.
        """
        env = {
            **os.environ,
            "GIT_CONFIG_GLOBAL": str(self.gitconfig),
            "OPENAI_API_KEY": "test-key",
            "EVAL_JUDGE_API_KEY": JUDGE_KEY,
            "EVAL_JUDGE_MODEL": "judge-test-model",
            "DJANGO_SETTINGS_MODULE": None,
            **variables,
        }
        return subprocess.run(
            [sys.executable, "-m", "tests._eval_real_world_e2e_runner", str(self.tmp), *options],
            cwd=REPO_ROOT, env={k: v for k, v in env.items() if v is not None}, timeout=180,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )

    def results(self):
        return list((self.tmp / "results").glob("*"))

    def judge_prompts(self):
        """What the judge was sent in the last run."""
        return json.loads((self.tmp / "judge_prompts.json").read_text(encoding="utf-8"))

    def run_and_load(self, *options, **variables):
        """The results file and the output of a run that succeeds."""
        result = self.run_main(*options, **variables)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.trap.exists())
        [path] = self.results()
        self.assertRegex(path.name, r"^real-world-\d{8}T\d{6}Z\.json$")
        return json.loads(path.read_text(encoding="utf-8")), result.stdout


class RunTest(RunTestCase):

    def test_no_fixtures(self):
        # Nor any judge to ask.
        result = self.run_main("--runs", "3", EVAL_JUDGE_API_KEY=None, EVAL_JUDGE_MODEL=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("No real-world fixtures", result.stdout)
        self.assertEqual(self.results(), [])

    @requires_sqlite_vec
    def test_the_results_file(self):
        self.write_fixture()
        data, output = self.run_and_load(
            "--runs", "2", "--fixture", FIXTURE["name"], "--no-judge",
            EVAL_JUDGE_API_KEY=None, EVAL_JUDGE_MODEL=None,
        )
        self.assertEqual(data["fixture_set"], "real_world")
        self.assertRegex(data["git_sha"], "^[0-9a-f]{40}$")
        self.assertEqual(data["generator_model"], "gpt-6-luna")
        self.assertEqual(data["embedding_model"], "text-embedding-3-small")
        self.assertEqual(data["runs"], 2)
        fixture = data["fixtures"][FIXTURE["name"]]
        self.assertEqual(fixture["commit"], self.sha)
        self.assertEqual(fixture["repo_url"], FIXTURE["repo_url"])
        self.assertEqual((fixture["frames"]["total"], fixture["frames"]["mapped"]), (2, 1))
        [unmapped] = fixture["frames"]["unmapped"]
        self.assertEqual((unmapped["function"], unmapped["candidates"]), ("_get_response", []))
        self.assertEqual(fixture["line_drift"], {"matches": 1, "mismatches": []})
        self.assertEqual((fixture["index"]["files"], fixture["index"]["chunks"]), (3, 4))
        self.assertFalse(fixture["index"]["reused"])

        self.assertEqual(
            [(call["rag_enabled"], call["run_index"]) for call in data["calls"]],
            [(False, 0), (False, 1), (True, 0), (True, 1)],
        )
        for call in data["calls"]:
            self.assertEqual(call["fixture"], FIXTURE["name"])
            self.assertEqual(call["explanation"], "Mocked explanation.")
            self.assertEqual(call["traceback"], TRACEBACK)
            self.assertEqual(bool(call.get("retrieval")), call["rag_enabled"])
            self.assertEqual("context" in call, call["rag_enabled"])
        self.assertIn(
            {"path": "src/shop/views.py", "start_line": 1, "end_line": 3, "text": VIEWS.rstrip()},
            data["calls"][-1]["context"],
        )

        self.assertLessEqual(set(data), {
            "fixture_set", "timestamp", "git_sha", "generator_model", "embedding_model", "runs",
            "fixtures", "calls",
        })
        self.assertEqual(self.judge_prompts(), [])
        self.assertIn("Generation failures: 0 of 4 calls. Nothing was judged.", output)

    @requires_sqlite_vec
    def test_the_calls_of_each_arm(self):
        self.write_fixture()
        data, output = self.run_and_load("--runs", "2", "--arms", "off,c1,a", "--no-judge")
        self.assertEqual(
            [(call["arm"], call["run_index"]) for call in data["calls"]],
            [(arm, run_index) for arm in ("off", "c1", "a") for run_index in (0, 1)],
        )
        for call in data["calls"][2:4]:
            self.assertEqual(call["pinned"], [["src/shop/views.py", 1, 3]])
            self.assertEqual(
                call["context"][0],
                {"path": "src/shop/views.py", "start_line": 1, "end_line": 3, "text": VIEWS.rstrip()},
            )
        # One index for all of them.
        self.assertEqual(output.count("indexing"), 1)
        self.assertNotIn("reusing", output)

    @requires_sqlite_vec
    def test_the_judgments(self):
        self.write_fixture()
        self.write_fixture(
            name="acme_other_file", fix_in_traceback=False,
            expected_fix_locations=["src/shop/models.py:Order"],
        )
        data, output = self.run_and_load("--runs", "2", "--seed", "7", "--judge-concurrency", "2")
        self.assertEqual(data["fixture_set"], "real_world")
        self.assertEqual(data["judge_model"], "judge-test-model")
        self.assertEqual(data["seed"], 7)
        self.assertEqual(data["timing"]["judge_concurrency"], 2)

        rng = random.Random(7)
        positions = [rng.random() < 0.5 for _ in range(4)]
        self.assertEqual(
            [
                (j["fixture"], j["group"], j["run_index"], j["rag_on_is_a"], j["winner_side"])
                for j in data["judgments"]
            ],
            [
                (name, group, run_index, on_is_a, "rag_on" if on_is_a else "rag_off")
                for (name, group, run_index), on_is_a in zip(
                    [
                        ("acme_no_orders", "fix_in_traceback", 0),
                        ("acme_no_orders", "fix_in_traceback", 1),
                        ("acme_other_file", "fix_outside_traceback", 0),
                        ("acme_other_file", "fix_outside_traceback", 1),
                    ],
                    positions,
                )
            ],
        )
        self.assertEqual({(j["candidate"], j["baseline"]) for j in data["judgments"]}, {("a", "off")})
        tallies = data["tallies"]
        self.assertEqual(
            tallies["wins_by_group"]["overall"],
            {"rag_on": sum(positions), "rag_off": 4 - sum(positions), "tie": 0},
        )
        self.assertEqual(tallies["generation"], {"failures": 0, "calls": 8})
        self.assertEqual(tallies["retrieval"], {"failures": 0, "calls": 4})
        self.assertEqual(tallies["overlap_split"]["unknown"], 0)
        source = data["judge_sources"]["acme_no_orders"]
        views = self.checkouts_dir / f"shop-{self.sha}" / "src/shop/views.py"
        self.assertEqual(source["spans"], [[str(views), 1, 3]])
        self.assertEqual(source["sha256"], hashlib.sha256(source["text"].encode()).hexdigest())
        self.assertNotIn("models.py", source["text"])
        # What the prompt carried, but for the function that the judge has anyway.
        context = [call for call in data["calls"] if call["rag_enabled"]][0]["context"]
        added = sorted(
            [chunk["path"], chunk["start_line"], chunk["end_line"]]
            for chunk in context if chunk["path"] != "src/shop/views.py"
        )
        self.assertEqual(len(added), 2)
        self.assertEqual([j["source_added"] for j in data["judgments"][:2]], [added] * 2)

        for line in (
            "1 of 2 frames mapped to the source; recorded lines: 1 match it, 0 drifted",
            "Retrieval failures: 0 of 4 RAG-on calls",
            "generator: gpt-6-luna   judge: judge-test-model",
            "PROVISIONAL: the judge is not yet calibrated",
            f"Group overall: RAG-on {sum(positions)}, RAG-off {4 - sum(positions)}, tie 0  (of 4)",
            "Group fix_outside_traceback no_overlap: comparisons=",
            "(concurrency 2, 0 retries)",
        ):
            self.assertIn(line, output)
        self.assertNotIn("Group A", output)
        self.assertNotIn("JUDGE FAILURES", output)

        # No line of the fix, short ones included, reaches the judge.
        prompts = self.judge_prompts()
        self.assertEqual(len(prompts), 4)
        added, _ = diff_lines(FIX_DIFF)
        self.assertEqual(
            added, {"if order is None:", "return render_empty_order_page(request)"}
        )
        for prompt in prompts:
            self.assertIn("order = find_latest_order(request)", prompt)
            self.assertIn("### src/shop/orders.py:", prompt)
            for line in added:
                self.assertNotIn(line, prompt)

    @requires_sqlite_vec
    def test_judge_failures(self):
        self.write_fixture()
        result = self.run_main(
            "--runs", "2", "--judge-concurrency", "1", EVAL_E2E_JUDGE_FAILURES="1"
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        [path] = self.results()
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual([j["judge_failure"] for j in data["judgments"]], [False, True])
        self.assertEqual(data["tallies"]["judge_failures"], 1)
        self.assertIn(f"Wrote {path}", result.stdout)
        lines = result.stdout.splitlines()
        banner = lines.index(
            "JUDGE FAILURES: 1 of 2 comparisons have no verdict. This run is incomplete."
        )
        # The first line of the summary proper.
        self.assertEqual(lines[banner + 1:banner + 3], ["", "generator: gpt-6-luna   judge: judge-test-model"])

    @requires_sqlite_vec
    def test_without_a_judge_nothing_is_paid_for(self):
        self.write_fixture()
        for variable in ("EVAL_JUDGE_API_KEY", "EVAL_JUDGE_MODEL"):
            with self.subTest(variable):
                result = self.run_main(**{variable: ""})
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"{variable} is not set", result.stderr)
                self.assertFalse(self.checkouts_dir.exists())

    @requires_sqlite_vec
    def test_a_leak_stops_the_run(self):
        self.write("src/shop/notes.txt", "return render_empty_order_page(request)")
        self.sha = self.commit()
        self.write_fixture()
        result = self.run_main()
        self.assertEqual(result.returncode, 1)
        self.assertIn("LEAK src/shop/notes.txt:1: ", result.stderr)
        self.assertEqual(self.results(), [])

    @requires_sqlite_vec
    def test_a_leak_to_the_judge_alone_stops_the_run(self):
        # The audit does not read this file, but it is a fix location.
        self.write("src/shop/notes.html", "return render_empty_order_page(request)")
        self.sha = self.commit()
        self.write_fixture(
            index_exclude=["src/shop/notes.html"],
            expected_fix_locations=["src/shop/views.py:latest_order", "src/shop/notes.html"],
        )
        result = self.run_main()
        self.assertEqual(result.returncode, 1)
        self.assertIn(
            "acme_no_orders: LEAK to the judge: return render_empty_order_page(request)",
            result.stderr,
        )
        self.assertNotIn("indexing", result.stdout)
        self.assertEqual(self.results(), [])

    @requires_sqlite_vec
    def test_a_leak_in_a_pin_stops_the_run(self):
        # The audit does not read this file, but the frame is in it.
        self.write(
            "src/shop/views.py",
            f"{VIEWS}\n\ndef other(request):\n    return render_empty_order_page(request)\n",
        )
        self.sha = self.commit()
        self.write_fixture(
            index_exclude=["src/shop/views.py"],
            expected_fix_locations=["src/shop/models.py:Order"], fix_in_traceback=False,
        )
        traceback = TRACEBACK.replace(
            "    return order.title", "    return render_empty_order_page(request)"
        ).replace("line 3, in latest_order", "line 7, in other")
        self.assertNotEqual(traceback, TRACEBACK)
        (self.fixtures_dir / FIXTURE["name"] / "traceback.txt").write_text(traceback)
        for arms in ("a,c1", "off,b1", "off,b2"):
            with self.subTest(arms):
                result = self.run_main("--arms", arms, "--no-judge")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(
                    "acme_no_orders: LEAK in a pin: return render_empty_order_page(request)",
                    result.stderr,
                )
                self.assertNotIn("indexing", result.stdout)
        # The arms without pins do not have it.
        self.assertEqual(self.run_main("--no-judge").returncode, 0)

    def test_options(self):
        self.write_fixture()
        for options, message in (
            (("--fixture", "another"), "no fixture named another"),
            (("--judge-concurrency", "0"), "--judge-concurrency must be at least 1"),
        ):
            with self.subTest(options):
                result = self.run_main(*options)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)


@requires_sqlite_vec
class ArmsRunTest(RunTestCase):

    def test_two_comparisons(self):
        self.write_fixture()
        data, output = self.run_and_load(
            "--runs", "2", "--arms", "a,c1,c2", "--seed", "7", "--judge-concurrency", "2"
        )
        self.assertEqual(
            [(j["candidate"], j["baseline"], j["run_index"]) for j in data["judgments"]],
            [("c1", "a", 0), ("c1", "a", 1), ("c2", "a", 0), ("c2", "a", 1)],
        )
        rng = random.Random(7)
        self.assertEqual(
            [j["rag_on_is_a"] for j in data["judgments"]], [rng.random() < 0.5 for _ in range(4)]
        )
        self.assertEqual(list(data["tallies"]), ["c1_vs_a", "c2_vs_a"])
        for tallies in data["tallies"].values():
            self.assertEqual(sum(tallies["wins_by_group"]["overall"].values()), 2)
        self.assertEqual(len(self.judge_prompts()), 4)
        self.assertEqual(list(data["judge_sources"]), [FIXTURE["name"]])
        for line in (
            "By arm:\n  a: 2 calls, 0 generation failures, 0 retrieval failures, median latency ",
            "\n  c2: 2 calls, ",
            "\n== Arm c1 against arm a, the baseline ==\n",
            "\n== Arm c2 against arm a, the baseline ==\n",
        ):
            self.assertIn(line, output)

    def test_an_arm_that_does_not_retrieve(self):
        self.write_fixture()
        data, output = self.run_and_load("--arms", "c1,b1")
        pinned, twin = data["calls"]
        self.assertEqual([call["arm"] for call in data["calls"]], ["c1", "b1"])
        self.assertTrue(pinned["retrieval"])
        self.assertEqual((twin["rag_enabled"], twin["retrieval"]), (True, None))
        self.assertEqual(twin["pinned"], pinned["pinned"])
        self.assertEqual(twin["context"], pinned["context"][:1])
        [judgment] = data["judgments"]
        self.assertEqual((judgment["candidate"], judgment["baseline"]), ("b1", "c1"))
        # What c1 retrieved. The pin lies within a fixed segment.
        self.assertEqual(
            judgment["source_added"],
            sorted([c["path"], c["start_line"], c["end_line"]] for c in pinned["context"][1:]),
        )
        self.assertEqual(data["tallies"]["retrieval"], {"failures": 0, "calls": 1})
        self.assertIn("\n  c1: 1 calls, 0 generation failures, 0 retrieval failures, ", output)
        self.assertIn("\n  b1: 1 calls, 0 generation failures, median latency ", output)
        self.assertIn("\n== Arm b1 against arm c1, the baseline ==\n", output)

    def test_the_index_is_built_even_if_no_arm_retrieves(self):
        self.write_fixture()
        data, output = self.run_and_load("--arms", "off,b2", "--no-judge")
        self.assertEqual(output.count("indexing"), 1)
        self.assertEqual(data["fixtures"][FIXTURE["name"]]["index"]["chunks"], 4)
        self.assertNotIn("retrieval failures", output)

    def test_an_arm_against_rag_off(self):
        self.write_fixture()
        data, _ = self.run_and_load("--arms", "off,c1")
        [judgment] = data["judgments"]
        self.assertEqual((judgment["candidate"], judgment["baseline"]), ("c1", "off"))
        # The shape for one comparison.
        self.assertEqual(sum(data["tallies"]["wins_by_group"]["overall"].values()), 1)


@requires_sqlite_vec
class RejudgeTestCase(RunTestCase):
    """Runs --rejudge on a file that a run of the harness wrote."""

    def setUp(self):
        super().setUp()
        self.write_fixture()
        self.write_fixture(
            name="acme_other_file", fix_in_traceback=False,
            expected_fix_locations=["src/shop/models.py:Order"],
        )
        self.saved_path = self.tmp / "downloaded" / "saved.json"
        self.saved_path.parent.mkdir()

    def save_run(self, *options, **variables):
        """Two runs of both fixtures, so four pairs. The contents of the file."""
        result = self.run_main("--runs", "2", "--judge-concurrency", "1", *options, **variables)
        [path] = self.results()
        path.rename(self.saved_path)
        self.assertNotEqual(json.loads((self.tmp / "other_clients.json").read_text()), 0, result.stderr)
        return json.loads(self.saved_path.read_text(encoding="utf-8"))

    def save(self, results):
        self.saved_path.write_text(json.dumps(results, indent=2), encoding="utf-8")

    def rejudge(self, *options, status=0, **variables):
        """The new results file and the output, without a key for the generator."""
        before = self.saved_path.read_bytes()
        result = self.run_main(
            "--rejudge", str(self.saved_path), "--judge-concurrency", "1", *options,
            **{"OPENAI_API_KEY": None, **variables},
        )
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        self.assertEqual(self.saved_path.read_bytes(), before)
        self.assertEqual(json.loads((self.tmp / "other_clients.json").read_text()), 0)
        [path] = self.results()
        self.assertRegex(path.name, r"^real-world-\d{8}T\d{6}Z\.json$")
        return json.loads(path.read_text(encoding="utf-8")), result.stdout

    def assert_refused(self, message, *options, **variables):
        result = self.run_main("--rejudge", str(self.saved_path), *options, **variables)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertEqual(self.judge_prompts(), [])
        self.assertEqual(self.results(), [])


class RejudgeTest(RejudgeTestCase):

    def test_only_the_failures(self):
        saved = self.save_run("--seed", "7", EVAL_E2E_JUDGE_FAILURES="0,2")
        self.assertEqual(
            [j["judge_failure"] for j in saved["judgments"]], [True, False, True, False]
        )
        for number, judgment in enumerate(saved["judgments"]):
            judgment["reasoning"] = f"kept {number} \u2026"
            judgment["overlap"] = ["overlap", "no_overlap", "no_overlap", "unknown"][number]
        # The two runs can finish within the same second.
        saved["timestamp"] = "20260102T030405Z"
        self.save(saved)

        # A seed that would have drawn other positions.
        data, output = self.rejudge("--seed", "8")

        self.assertEqual(len(self.judge_prompts()), 2)
        for old, new in zip(saved["judgments"], data["judgments"]):
            for key in ("fixture", "group", "run_index", "rag_on_is_a", "overlap"):
                self.assertEqual(new[key], old[key])
            if old["judge_failure"]:
                self.assertIs(new["rejudged"], True)
                self.assertFalse(new["judge_failure"])
                self.assertEqual(new["winner_side"], "rag_on" if old["rag_on_is_a"] else "rag_off")
            else:
                self.assertEqual(json.dumps(new), json.dumps(old))
        self.assertEqual(len(data["judgments"]), 4)

        self.assertEqual(
            {key for key in data if key not in saved or data[key] != saved[key]},
            {"timestamp", "timing", "tallies", "judgments", "rejudged_from"},
        )
        self.assertEqual(
            data["timing"]["generator_seconds"], saved["timing"]["generator_seconds"]
        )
        self.assertEqual(data["rejudged_from"], {
            "file": "saved.json", "timestamp": saved["timestamp"], "git_sha": _git_sha(),
            "mode": "failures", "rejudged": 2,
        })
        on_wins = sum(j["rag_on_is_a"] for j in saved["judgments"])
        self.assertEqual(
            data["tallies"]["wins_by_group"]["overall"],
            {"rag_on": on_wins, "rag_off": 4 - on_wins, "tie": 0},
        )
        self.assertEqual(data["tallies"]["judge_failures"], 0)
        self.assertEqual(data["tallies"]["overlap_split"]["unknown"], 1)
        self.assertEqual(data["tallies"]["generation"], saved["tallies"]["generation"])
        self.assertIn(f"Judged 2 of the 4 pairs in {self.saved_path}", output)
        self.assertNotIn("JUDGE FAILURES", output)

    def test_the_generator_seconds_are_carried_over(self):
        saved = self.save_run()
        # Not a time that judging again could give.
        saved["timing"]["generator_seconds"] = 1234.5
        self.save(saved)
        data, output = self.rejudge("--rejudge-all")
        self.assertEqual(data["timing"]["generator_seconds"], 1234.5)
        self.assertIn("generator: 1234.5s", output)

    def test_no_generator_seconds_to_carry_over(self):
        saved = self.save_run("--no-judge", EVAL_JUDGE_API_KEY=None, EVAL_JUDGE_MODEL=None)
        self.assertNotIn("timing", saved)
        data, _ = self.rejudge()
        self.assertEqual(data["timing"]["generator_seconds"], 0.0)

    def test_a_pair_that_fails_again(self):
        self.save_run(EVAL_E2E_JUDGE_FAILURES="0,2")
        data, output = self.rejudge(status=1, EVAL_E2E_JUDGE_FAILURES="1")
        self.assertEqual(
            [j["judge_failure"] for j in data["judgments"]], [False, False, True, False]
        )
        self.assertIn("JUDGE FAILURES: 1 of 4 comparisons", output)

    def test_all_with_another_judge(self):
        saved = self.save_run("--seed", "7")
        # As if one call had given no explanation.
        [call] = [
            c for c in saved["calls"]
            if (c["fixture"], c["run_index"], c["rag_enabled"]) == ("acme_no_orders", 1, True)
        ]
        call.update(explanation=None, generation_failed=True)
        skipped = {
            "fixture": "acme_no_orders", "group": "fix_in_traceback", "run_index": 1,
            "rag_on_is_a": True, "judge_failure": False, "judgment_skipped": True,
            "generation_failed_sides": ["rag_on"], "retries": 0, "overlap": "overlap",
        }
        saved["judgments"][1] = skipped
        self.save(saved)

        data, _ = self.rejudge("--rejudge-all", EVAL_JUDGE_MODEL="another-judge")

        self.assertEqual(len(self.judge_prompts()), 3)
        self.assertEqual(data["judge_model"], "another-judge")
        self.assertEqual(data["judgments"][1], skipped)
        self.assertEqual(
            [j.get("rejudged", False) for j in data["judgments"]], [True, False, True, True]
        )
        self.assertEqual(
            [j["rag_on_is_a"] for j in data["judgments"]],
            [j["rag_on_is_a"] for j in saved["judgments"]],
        )
        self.assertEqual(data["seed"], 7)
        self.assertEqual(data["rejudged_from"]["mode"], "all")
        self.assertEqual(data["rejudged_from"]["rejudged"], 3)

    def test_a_file_without_judgments(self):
        saved = self.save_run("--no-judge", EVAL_JUDGE_API_KEY=None, EVAL_JUDGE_MODEL=None)
        self.assertNotIn("judgments", saved)
        saved["calls"][0].update(explanation=None, generation_failed=True)
        # As if it had been explained on another machine.
        text = json.dumps(saved).replace(str(self.checkouts_dir), "/elsewhere/checkouts")
        self.assertIn("/elsewhere/checkouts", text)
        self.save(json.loads(text))

        data, _ = self.rejudge("--seed", "7")

        self.assertEqual(len(self.judge_prompts()), 3)
        rng = random.Random(7)
        self.assertEqual(
            [j["rag_on_is_a"] for j in data["judgments"]], [rng.random() < 0.5 for _ in range(4)]
        )
        self.assertEqual(data["seed"], 7)
        self.assertEqual(data["judge_model"], "judge-test-model")
        self.assertEqual(data["judgments"][0]["generation_failed_sides"], ["rag_off"])
        self.assertNotIn("rejudged", data["judgments"][0])
        self.assertEqual(data["rejudged_from"]["rejudged"], 3)
        self.assertEqual(set(data["judge_sources"]), set(saved["fixtures"]))
        self.assertEqual(data["calls"], json.loads(text)["calls"])

        # The same as when the machine that explained it had judged it too.
        for path in self.results():
            path.unlink()
        here = self.save_run("--seed", "7")
        self.assertEqual(
            [j["overlap"] for j in data["judgments"]], [j["overlap"] for j in here["judgments"]]
        )
        self.assertIn("overlap", [j["overlap"] for j in data["judgments"]])

    FIXED_SOURCE_LINE = "judging on the fixed source alone."

    def test_the_source_is_that_of_the_run(self):
        saved = self.save_run("--seed", "7")
        prompts = self.judge_prompts()
        self.assertTrue(all(judgment["source_added"] for judgment in saved["judgments"]))
        # The context is all it takes, not the record of what was retrieved.
        for call in saved["calls"]:
            if call["rag_enabled"]:
                call["retrieval"] = None
        self.save(saved)

        data, output = self.rejudge("--rejudge-all")

        self.assertEqual(self.judge_prompts(), prompts)
        self.assertEqual(
            [j["source_added"] for j in data["judgments"]],
            [j["source_added"] for j in saved["judgments"]],
        )
        self.assertNotIn(self.FIXED_SOURCE_LINE, output)

    def test_a_file_from_before_the_context_was_recorded(self):
        saved = self.save_run("--seed", "7")
        for judgment in saved["judgments"]:
            del judgment["source_added"]
        expected = [
            build_judge_prompt(
                TRACEBACK,
                judge_fixture(self.fixture(expected_fix_locations=locations)),
                saved["judge_sources"][name]["text"],
                "Mocked explanation.", "Mocked explanation.",
            )
            for name, locations in (
                ("acme_no_orders", FIXTURE["expected_fix_locations"]),
                ("acme_other_file", ["src/shop/models.py:Order"]),
            )
            for _ in range(2)
        ]
        rag_on = [call for call in saved["calls"] if call["rag_enabled"]]
        # Without it in one call, the others' is not used either.
        for calls in (rag_on[:1], rag_on[1:]):
            for call in calls:
                del call["context"]
            self.save(saved)
            with self.subTest(without=len(calls)):
                data, output = self.rejudge("--rejudge-all")
                self.assertEqual(self.judge_prompts(), expected)
                self.assertEqual([j["source_added"] for j in data["judgments"]], [[]] * 4)
                self.assertEqual(output.count(self.FIXED_SOURCE_LINE), 1)
            for path in self.results():
                path.unlink()

    def test_nothing_to_judge(self):
        self.save_run()
        result = self.run_main("--rejudge", str(self.saved_path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Nothing to do", result.stdout)
        self.assertEqual(self.judge_prompts(), [])
        self.assertEqual(self.results(), [])


class RejudgeArmsTest(RejudgeTestCase):

    ARMS = ("--arms", "a,c1,c2", "--seed", "7")

    def test_only_the_failures_of_each_comparison(self):
        # Of eight pairs, four per comparison.
        saved = self.save_run(*self.ARMS, EVAL_E2E_JUDGE_FAILURES="1,4,6")
        prompts = self.judge_prompts()
        data, output = self.rejudge("--seed", "8")
        self.assertEqual(self.judge_prompts(), [prompts[number] for number in (1, 4, 6)])
        for number, (old, new) in enumerate(zip(saved["judgments"], data["judgments"])):
            if number in (1, 4, 6):
                self.assertTrue(old["judge_failure"])
                self.assertFalse(new["judge_failure"])
                self.assertIs(new["rejudged"], True)
                for key in (
                    "candidate", "baseline", "fixture", "run_index", "rag_on_is_a", "source_added",
                    "overlap",
                ):
                    self.assertEqual(new[key], old[key])
            else:
                self.assertEqual(json.dumps(new), json.dumps(old))
        self.assertEqual(len(data["judgments"]), 8)
        self.assertEqual(
            [(key, tallies["judge_failures"]) for key, tallies in saved["tallies"].items()],
            [("c1_vs_a", 1), ("c2_vs_a", 2)],
        )
        for key in saved["tallies"]:
            tallies = data["tallies"][key]
            self.assertEqual(tallies["judge_failures"], 0)
            self.assertEqual(sum(tallies["wins_by_group"]["overall"].values()), 4)
        self.assertEqual(data["calls"], saved["calls"])
        self.assertEqual(data["rejudged_from"]["rejudged"], 3)
        self.assertIn(f"Judged 3 of the 8 pairs in {self.saved_path}", output)
        self.assertIn("== Arm c2 against arm a, the baseline ==", output)

    def test_a_file_without_judgments(self):
        self.save_run(*self.ARMS)
        judged_at_once = json.loads(self.saved_path.read_text(encoding="utf-8"))
        prompts = self.judge_prompts()
        saved = dict(judged_at_once)
        for key in ("judgments", "tallies", "judge_model", "judge_sources", "seed", "timing"):
            del saved[key]
        self.save(saved)
        data, _ = self.rejudge("--seed", "7")
        self.assertEqual(self.judge_prompts(), prompts)
        self.assertEqual(data["tallies"], judged_at_once["tallies"])
        self.assertEqual(
            data["judgments"],
            [{**judgment, "rejudged": True} for judgment in judged_at_once["judgments"]],
        )

    def test_an_arm_that_does_not_retrieve(self):
        # Of four pairs.
        saved = self.save_run("--arms", "c1,b1", "--seed", "7", EVAL_E2E_JUDGE_FAILURES="2")
        prompts = self.judge_prompts()
        data, output = self.rejudge()
        self.assertEqual(self.judge_prompts(), [prompts[2]])
        self.assertNotIn("judging on the fixed source alone.", output)
        self.assertEqual(data["calls"], saved["calls"])
        for key in ("source_added", "overlap", "rag_on_is_a"):
            self.assertEqual(data["judgments"][2][key], saved["judgments"][2][key])
        self.assertEqual(data["tallies"]["judge_failures"], 0)
        # Two fixtures with two runs each, of arm c1 alone.
        self.assertEqual(data["tallies"]["retrieval"], {"failures": 0, "calls": 4})

    def test_one_call_without_its_context(self):
        saved = self.save_run(*self.ARMS)
        # Of the baseline, and it goes for the pairs of the other fixture too.
        del saved["calls"][0]["context"]
        self.assertEqual(saved["calls"][0]["arm"], "a")
        self.save(saved)
        data, output = self.rejudge("--rejudge-all")
        self.assertEqual([j["source_added"] for j in data["judgments"]], [[]] * 8)
        self.assertIn("judging on the fixed source alone.", output)

    def test_what_stops_it(self):
        self.save_run(*self.ARMS, EVAL_E2E_JUDGE_FAILURES="6")
        self.assert_refused(
            "judged by judge-test-model, but EVAL_JUDGE_MODEL is another-judge",
            EVAL_JUDGE_MODEL="another-judge",
        )
        saved = json.loads(self.saved_path.read_text(encoding="utf-8"))
        saved["judge_sources"]["acme_no_orders"]["sha256"] = "0"
        self.save(saved)
        self.assert_refused("acme_no_orders: the source for the judge is not what it was")

    def test_a_file_from_before_the_arms_were_recorded(self):
        saved = self.save_run("--seed", "7", EVAL_E2E_JUDGE_FAILURES="0,2")
        judged = {}
        for with_arms in (True, False):
            if not with_arms:
                for record in saved["calls"] + saved["judgments"]:
                    for key in ("arm", "candidate", "baseline"):
                        record.pop(key, None)
                self.save(saved)
            data, output = self.rejudge()
            judged[with_arms] = data, self.judge_prompts(), output.partition("Judged ")[2]
            for path in self.results():
                path.unlink()
        (new, new_prompts, _), (old, old_prompts, old_output) = judged[True], judged[False]
        self.assertEqual(len(old_prompts), 2)
        self.assertEqual(old_prompts, new_prompts)
        self.assertEqual(old["tallies"], new["tallies"])
        self.assertEqual(old["calls"], saved["calls"])
        # One comparison, of a against off. What is kept stays as it is.
        self.assertEqual(
            [(j.get("candidate"), j.get("baseline")) for j in old["judgments"]],
            [("a", "off"), (None, None)] * 2,
        )
        self.assertEqual(old["judgments"][1::2], saved["judgments"][1::2])
        self.assertEqual(old["judgments"][::2], new["judgments"][::2])
        self.assertIn("Group overall: RAG-on ", old_output)


class RejudgeRefusedTest(RejudgeTestCase):

    def test_what_stops_it(self):
        saved = self.save_run(EVAL_E2E_JUDGE_FAILURES="0")
        self.assert_refused(
            "judged by judge-test-model, but EVAL_JUDGE_MODEL is another-judge",
            EVAL_JUDGE_MODEL="another-judge",
        )
        self.assert_refused("EVAL_JUDGE_API_KEY is not set", EVAL_JUDGE_API_KEY=None)

        def changed(change):
            results = json.loads(json.dumps(saved))
            change(results)
            self.save(results)

        # The fixture whose pairs all have verdicts counts too.
        changed(lambda results: results["judge_sources"]["acme_other_file"].update(sha256="0"))
        self.assert_refused("acme_other_file: the source for the judge is not what it was")
        self.assert_refused("the source for the judge is not what it was", "--rejudge-all")
        changed(lambda results: results["fixtures"]["acme_no_orders"].update(commit="f" * 40))
        self.assert_refused(f"acme_no_orders: explained at commit {'f' * 40}, but")
        changed(lambda results: results["fixtures"].update(gone={"commit": self.sha}))
        self.assert_refused("gone: there is no such fixture any more")
        changed(lambda results: results.pop("fixture_set"))
        self.assert_refused("is not a results file of the real-world fixtures")
        self.saved_path.write_text("{", encoding="utf-8")
        self.assert_refused("cannot read")
        self.saved_path.unlink()
        self.assert_refused("cannot read")

    def test_options(self):
        rejudge = ("--rejudge", str(self.saved_path))
        for options, message in (
            ((*rejudge, "--runs", "1"), "--rejudge cannot be combined with --runs"),
            ((*rejudge, "--fixture", "acme_no_orders"), "cannot be combined with --fixture"),
            ((*rejudge, "--no-judge"), "cannot be combined with --no-judge"),
            ((*rejudge, "--allow-index-cost"), "cannot be combined with --allow-index-cost"),
            (("--rejudge-all",), "--rejudge-all needs --rejudge"),
        ):
            with self.subTest(options):
                result = self.run_main(*options)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)


class RejudgePartsTest(unittest.TestCase):

    CHECKOUT = Path("/here/checkouts") / f"shop-{'a' * 40}"

    def call(self, *paths):
        candidates = [{"file_path": path, "start_line": 1, "returned": True} for path in paths]
        return {"fixture": "f", "retrieval": {"top_k": 4, "candidates": candidates}}

    def test_retrieved_paths_of_another_machine(self):
        call = self.call(f"/there/x/{self.CHECKOUT.name}/src/shop/views.py")
        moved = rejudge.relocate_retrieval(call, self.CHECKOUT)
        self.assertEqual(moved, self.call(str(self.CHECKOUT / "src/shop/views.py")))
        self.assertEqual(rejudge.relocate_retrieval(moved, self.CHECKOUT), moved)

    def test_a_path_that_cannot_be_matched_makes_the_overlap_unknown(self):
        known = str(self.CHECKOUT / "src/shop/views.py")
        for path in ("/there/shop/src/shop/views.py", f"/there/shop-{'b' * 40}/src/shop/views.py"):
            with self.subTest(path):
                moved = rejudge.relocate_retrieval(self.call(known, path), self.CHECKOUT)
                self.assertIsNone(moved["retrieval"])
                self.assertEqual(comparison_overlap(moved["retrieval"], []), "unknown")

    def test_a_call_without_retrieval(self):
        for call in ({"fixture": "f"}, {"fixture": "f", "retrieval": None}):
            self.assertEqual(rejudge.relocate_retrieval(call, self.CHECKOUT), call)

    def test_a_new_file_never_replaces_one(self):
        """Not even the file that is judged again, within the same second."""
        with tempfile.TemporaryDirectory() as tmp:
            first = run_module._new_timestamp(Path(tmp))
            run_module._results_path(Path(tmp), first).touch()
            self.assertGreater(run_module._new_timestamp(Path(tmp)), first)


if __name__ == "__main__":
    unittest.main()
