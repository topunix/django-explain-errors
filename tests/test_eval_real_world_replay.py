"""Tests for the replay of recorded tracebacks (evals/real_world/).

No network and no model: the source repository is made up and created in a
temporary directory, and every client is a mock.
"""
import contextlib
import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from django.test import override_settings

from evals.real_world import index as index_module
from evals.real_world.frames import (
    check_lines,
    describe_frames,
    drifted_lines,
    map_frames,
)
from evals.real_world.index import IndexBuildError, get_index, index_settings
from evals.real_world.loader import RealWorldFixture
from tests._eval_real_world_e2e_runner import fake_client
from tests.test_eval_real_world import (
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
        first, last = describe_frames(mapped, check_lines(mapped, checkout))
        self.assertEqual(
            first,
            "AMBIGUOUS /home/user/shop/views.py:3: "
            "could be src/shop/old/shop/views.py, src/shop/views.py",
        )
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

    def test_nothing_to_index(self):
        with self.assertRaisesRegex(IndexBuildError, "nothing to index"):
            self.get_index(index_exclude=("*",))

    def test_a_failed_embedding_call(self):
        import openai

        self.client.embeddings.create.side_effect = openai.OpenAIError("too many tokens")
        with self.assertRaisesRegex(IndexBuildError, "acme_no_orders: .*too many tokens"):
            self.get_index()
        self.client.embeddings.create.side_effect = None


if __name__ == "__main__":
    unittest.main()
