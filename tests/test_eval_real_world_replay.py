"""Tests for the replay of recorded tracebacks (evals/real_world/).

No network and no model: the source repository is made up and created in a
temporary directory, and every client is a mock.
"""
import unittest

from evals.real_world.frames import (
    check_lines,
    describe_frames,
    drifted_lines,
    map_frames,
)
from evals.real_world.loader import RealWorldFixture
from tests.test_eval_real_world import (
    FIX_DIFF,
    FIXTURE,
    TRACEBACK,
    VIEWS,
    SourceRepositoryTestCase,
)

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


if __name__ == "__main__":
    unittest.main()
