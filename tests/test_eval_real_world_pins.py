"""Tests for the pinned source of a traceback's project frames
(evals/real_world/pins.py).

No network and no model: the source is made up.
"""
import sys
import unittest

from evals.real_world.frames import map_frames
from evals.real_world.pins import every_frame_pins, innermost_pins
from tests.test_eval_real_world import DEBUG_PAGE_TRACEBACK, VIEWS
from tests.test_eval_real_world_judging import JudgingTestCase


def traceback_of(*frames):
    """A traceback with these frames, "path:line", the innermost last."""
    lines = "".join(
        '  File "/srv/acme/src/shop/{}", line {}, in f\n'.format(*frame.split(":"))
        for frame in frames
    )
    return f"Traceback (most recent call last):\n{lines}AttributeError: a\n"


class PinsTestCase(JudgingTestCase):

    def mapped(self, *frames):
        return self.mapped_from(traceback_of(*frames))

    def mapped_from(self, traceback):
        return map_frames(self.fixture(traceback=traceback), self.checkout)

    def label(self, pin):
        path = pin["file_path"].partition(f"{self.checkout}/src/shop/")[2]
        return f"{path}:{pin['start_line']}-{pin['end_line']}"

    def innermost(self, *frames):
        return [self.label(pin) for pin in innermost_pins(self.mapped(*frames), self.checkout)]

    def every(self, *frames):
        return [self.label(pin) for pin in every_frame_pins(self.mapped(*frames), self.checkout)]


class FrameSpanTest(PinsTestCase):

    def test_the_smallest_definition_around_the_line(self):
        for what, line, lines in (
            ("a function", 7, "6-7"),
            ("a method", 22, "21-22"),
            ("a method with decorators", 19, "13-19"),
            ("a decorator", 14, "13-19"),
            ("a function in a method", 18, "17-18"),
            ("a class body", 11, "10-22"),
            ("between two methods", 20, "10-22"),
        ):
            with self.subTest(what):
                self.assertEqual(self.innermost(f"models.py:{line}"), [f"models.py:{lines}"])

    def test_a_line_in_no_definition(self):
        filler = "".join(f"x{number} = {number}\n" for number in range(1, 41))
        self.write("src/shop/settings.py", filler)
        self.write("src/shop/order.html", "<p>\n" * 40)
        self.write("src/shop/old.py", "print 'a'\n" * 39 + "def f(): pass\n")
        for name in ("settings.py", "order.html", "old.py"):
            for line, lines in ((20, "10-30"), (3, "1-13"), (38, "28-40")):
                with self.subTest(name, line=line):
                    self.assertEqual(self.innermost(f"{name}:{line}"), [f"{name}:{lines}"])
        self.assertEqual(self.innermost("models.py:3"), ["models.py:1-13"])

    def test_a_frame_without_a_usable_line(self):
        for line in (0, 300):
            with self.subTest(line):
                self.assertEqual(self.innermost(f"models.py:{line}"), [])

    def test_a_frame_that_the_debug_page_has_no_line_for(self):
        self.write("src/shop/forms.py", "x = 1\n")
        traceback = DEBUG_PAGE_TRACEBACK
        without_line = [
            one._replace(path="src/shop/forms.py")
            for one in self.mapped_from(traceback) if one.frame.line == 0
        ]
        self.assertEqual(len(without_line), 1)
        self.assertEqual(innermost_pins(without_line, self.checkout), [])


class PinsTest(PinsTestCase):

    def test_a_pin_is_a_chunk_of_the_package(self):
        [pin] = innermost_pins(self.mapped("views.py:3"), self.checkout)
        self.assertEqual(pin, {
            "file_path": str(self.checkout / "src/shop/views.py"),
            "start_line": 1, "end_line": 3, "chunk_text": VIEWS.rstrip(),
        })

    def test_the_innermost_project_frame_alone(self):
        self.assertEqual(
            self.innermost("models.py:7", "views.py:3", "elsewhere.py:9"), ["views.py:1-3"]
        )

    def test_the_innermost_frame_is_not_replaced_if_it_has_no_line(self):
        self.assertEqual(self.innermost("views.py:3", "models.py:0"), [])
        self.assertEqual(self.every("views.py:3", "models.py:0"), ["views.py:1-3"])

    def test_every_project_frame_from_the_innermost_outward(self):
        self.assertEqual(
            self.every("views.py:3", "elsewhere.py:9", "models.py:22", "models.py:7"),
            ["models.py:6-7", "models.py:21-22", "views.py:1-3"],
        )

    def test_each_span_once_where_it_is_innermost(self):
        self.assertEqual(
            self.every("models.py:22", "views.py:2", "models.py:11", "models.py:21", "views.py:3"),
            # The class is another span than that of its method.
            ["views.py:1-3", "models.py:21-22", "models.py:10-22"],
        )

    def test_no_project_frame(self):
        self.assertEqual(self.innermost("elsewhere.py:9"), [])
        self.assertEqual(self.every("elsewhere.py:9"), [])

    def test_a_pin_is_redacted_and_not_run(self):
        ran = self.checkout / "ran"
        self.write(
            "src/shop/client.py",
            f"open({str(ran)!r}, 'w').close()\n"
            "def connect():\n    password = 'hunter2'\n    return 1\n",
        )
        before = set(sys.modules)
        [pin] = innermost_pins(self.mapped("client.py:4"), self.checkout)
        self.assertEqual(pin["chunk_text"], "def connect():\n    [REDACTED]\n    return 1")
        self.assertFalse(ran.exists())
        self.assertEqual(set(sys.modules), before)


if __name__ == "__main__":
    unittest.main()
