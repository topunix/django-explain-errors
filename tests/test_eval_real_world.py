"""Tests for the storage of fixtures drawn from real projects
(evals/real_world/).

No network: every fixture and every source repository here is made up and
created in a temporary directory.
"""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evals.real_world import audit
from evals.real_world.fetch import CHECKOUTS_DIR, FetchError, fetch_source
from evals.real_world.loader import (
    DEFAULT_EXCLUDE_DIRS,
    FIXTURES_DIR,
    FixtureError,
    RealWorldFixture,
    load_fixtures,
)
from evals.real_world.tracebacks import (
    is_library_file,
    names_file,
    parse_traceback,
    scrub_traceback,
)
from explain_errors.rag.indexer import DEFAULT_EXCLUDE

TRACEBACK = """\
Traceback (most recent call last):
  File "/usr/lib/python3.12/site-packages/django/core/handlers/base.py", line 197, in _get_response
    response = wrapped_callback(request, *callback_args, **callback_kwargs)
  File "/home/user/acme/src/shop/views.py", line 3, in latest_order
    return order.title
AttributeError: 'NoneType' object has no attribute 'title'
"""

FIX_DIFF = """\
diff --git a/src/shop/views.py b/src/shop/views.py
--- a/src/shop/views.py
+++ b/src/shop/views.py
@@ -1,3 +1,5 @@
 def latest_order(request):
     order = find_latest_order(request)
+    if order is None:
+        return render_empty_order_page(request)
     return order.title
"""

FIXTURE = {
    "name": "acme_no_orders",
    "repo_url": "https://github.com/acme/shop",
    "license": "BSD-3-Clause",
    "issue_url": "https://github.com/acme/shop/issues/4321",
    "fix_url": "https://github.com/acme/shop/pull/4330",
    "pre_fix_sha": "a" * 40,
    "fix_sha": "b" * 40,
    "expected_exception": "AttributeError",
    "exception_message": "'NoneType' object has no attribute 'title'",
    "expected_cause": "latest_order uses the order without checking for None",
    "expected_fix_locations": ["src/shop/views.py:latest_order"],
    "fix_in_traceback": True,
    "source_paths": ["src/shop"],
    "index_exclude": [],
    "realistic_lines": [],
}


class LoaderTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fixtures_dir = Path(tmp.name)

    def write(self, traceback=TRACEBACK, fix_diff=FIX_DIFF, directory="acme_no_orders", **changes):
        path = self.fixtures_dir / directory
        path.mkdir(exist_ok=True)
        (path / "fixture.json").write_text(json.dumps({**FIXTURE, **changes}), encoding="utf-8")
        (path / "traceback.txt").write_bytes(traceback.encode("utf-8"))
        (path / "fix.diff").write_bytes(fix_diff.encode("utf-8"))
        return path

    def assert_rejected(self, field):
        with self.assertRaises(FixtureError) as caught:
            load_fixtures(self.fixtures_dir)
        self.assertRegex(str(caught.exception), rf"(?m)^acme_no_orders: {field}: ")

    def test_a_valid_fixture(self):
        self.write(fix_diff=FIX_DIFF.replace("\n", "\r\n"))
        (self.fixtures_dir / ".gitkeep").touch()
        [fixture] = load_fixtures(self.fixtures_dir)
        self.assertEqual(fixture.name, "acme_no_orders")
        self.assertEqual(fixture.expected_fix_locations, ("src/shop/views.py:latest_order",))
        self.assertEqual(fixture.traceback, TRACEBACK)
        self.assertEqual(fixture.fix_diff, FIX_DIFF.replace("\n", "\r\n"))

    def test_fixtures_come_in_name_order(self):
        for name in ("b", "c", "a"):
            self.write(directory=name, name=name)
        self.assertEqual([f.name for f in load_fixtures(self.fixtures_dir)], ["a", "b", "c"])

    def test_licenses(self):
        for license in ("MIT", "BSD-2-Clause", "BSD-3-Clause", "Apache-2.0"):
            self.write(license=license)
            self.assertEqual(load_fixtures(self.fixtures_dir)[0].license, license)
        for license in ("GPL-3.0-only", "BSD", "mit"):
            with self.subTest(license):
                self.write(license=license)
                self.assert_rejected("license")

    def test_hashes(self):
        for field in ("pre_fix_sha", "fix_sha"):
            for sha in ("a" * 39, "a" * 41, "g" * 40, "a" * 40 + "\n"):
                with self.subTest(field=field, sha=sha):
                    self.write(**{field: sha})
                    self.assert_rejected(field)

    def test_repo_url(self):
        for url in (
            "http://github.com/acme/shop",
            "git@github.com:acme/shop",
            "https://gitlab.com/acme/shop",
            "https://github.com.example.org/acme/shop",
            "https://github.com/acme",
            "https://github.com/acme/shop.git",
        ):
            with self.subTest(url):
                self.write(repo_url=url)
                self.assert_rejected("repo_url")

    def test_issue_and_fix_urls(self):
        for field, url in (
            ("issue_url", "https://github.com/acme/shop/pull/4321"),
            ("issue_url", "https://github.com/other/shop/issues/4321"),
            ("fix_url", "https://github.com/acme/shop/commit/" + "b" * 40),
        ):
            with self.subTest(url):
                self.write(**{field: url})
                self.assert_rejected(field)

    def test_missing_files(self):
        for filename in ("traceback.txt", "fix.diff", "fixture.json"):
            with self.subTest(filename):
                (self.write() / filename).unlink()
                self.assert_rejected(filename)

    def test_fixture_json_shape(self):
        path = self.write() / "fixture.json"
        without_cause = {k: v for k, v in FIXTURE.items() if k != "expected_cause"}
        for text in ("{", "[]", json.dumps(without_cause), json.dumps({**FIXTURE, "extra": 1})):
            with self.subTest(text[:20]):
                path.write_text(text, encoding="utf-8")
                self.assert_rejected("fixture.json")

    def test_field_types(self):
        for field, value in (
            ("fix_in_traceback", "true"),
            ("source_paths", "src"),
            ("index_exclude", [1]),
            ("realistic_lines", "return render_empty_order_page(request)"),
            ("realistic_lines", [1]),
            ("expected_cause", ""),
            ("name", "another_name"),
        ):
            with self.subTest(field):
                self.write(**{field: value})
                self.assert_rejected(field)

    def test_index_exclude_dirs(self):
        self.write()
        self.assertEqual(load_fixtures(self.fixtures_dir)[0].index_exclude_dirs, DEFAULT_EXCLUDE_DIRS)
        self.write(index_exclude_dirs=[])
        self.assertEqual(load_fixtures(self.fixtures_dir)[0].index_exclude_dirs, ())
        for value in ("tests", [1], ["src/tests"], [""]):
            with self.subTest(value):
                self.write(index_exclude_dirs=value)
                self.assert_rejected("index_exclude_dirs")

    def test_the_package_leaves_out_nothing_more(self):
        self.assertLessEqual(set(DEFAULT_EXCLUDE), set(DEFAULT_EXCLUDE_DIRS))

    def test_the_exception_message_is_the_tracebacks(self):
        multi_line = 'relation "shop_order" does not exist\nLINE 1: SELECT 1\n               ^'
        page = "\nException Type: DoesNotExist at /orders/\nException Value: No order.\n"
        for name, message, ending in (
            ("ValueError", "a: b", "ValueError: a: b\n"),
            ("KeyError", "'a'", "KeyError: 'a'\n"),
            ("NotImplementedError", "", "NotImplementedError\n"),
            ("ProgrammingError", multi_line, f"django.db.utils.ProgrammingError: {multi_line}\n"),
            ("DoesNotExist", "No order.", "shop.models.Order.DoesNotExist: No order.\n"),
            ("Order.DoesNotExist", "No order.", page),
            # The reviewer sees the last line in the audit.
            ("ValueError", "a", "ValueError: a\n[INFO] worker restarted\n"),
        ):
            traceback = TRACEBACK.rpartition("AttributeError")[0] + ending
            with self.subTest(ending):
                self.write(traceback, expected_exception=name, exception_message=message)
                [fixture] = load_fixtures(self.fixtures_dir)
                self.assertEqual(fixture.exception_message, message)
                for change in (
                    {"exception_message": message + "x"},
                    {"exception_message": message[:-1] or "x"},
                    {"expected_exception": name + "x"},
                ):
                    self.write(
                        traceback,
                        **{"expected_exception": name, "exception_message": message, **change},
                    )
                    self.assert_rejected("exception_message")

    def test_a_traceback_without_frames(self):
        self.write(traceback="Traceback (most recent call last):\nValueError: views.py\n")
        self.assert_rejected("traceback.txt")

    def test_frames_after_the_exception(self):
        self.write(traceback=TRACEBACK.replace("\n    ", "\n"))
        with self.assertRaisesRegex(FixtureError, "traceback.txt: .*lost their indentation"):
            load_fixtures(self.fixtures_dir)

    def test_number_of_entries(self):
        location = "src/shop/views.py:latest_order"
        self.write(expected_fix_locations=[location, "src/shop/urls.py"])
        self.assertEqual(len(load_fixtures(self.fixtures_dir)), 1)
        for field, value in (
            ("expected_fix_locations", []),
            ("expected_fix_locations", [location] * 3),
            ("source_paths", []),
        ):
            with self.subTest(field=field, value=value):
                self.write(**{field: value})
                self.assert_rejected(field)

    def test_realistic_lines_are_added_lines_of_the_fix(self):
        line = "return render_empty_order_page(request)"
        self.write(realistic_lines=[line])
        self.assertEqual(load_fixtures(self.fixtures_dir)[0].realistic_lines, (line,))
        for other in ("return order.title", "    " + line, line[:-1], "not in the diff at all"):
            with self.subTest(other):
                self.write(realistic_lines=[line, other])
                self.assert_rejected("realistic_lines")

    def test_traceback_without_the_header(self):
        self.write(traceback=TRACEBACK.partition("\n")[2])
        self.assert_rejected("traceback.txt")

    def test_traceback_with_a_user_name(self):
        for path in (
            "/home/jdoe/acme/src/shop/views.py",
            "/Users/jdoe/acme/src/shop/views.py",
            r"C:\Users\Jane Doe\acme\src\shop\views.py",
        ):
            with self.subTest(path):
                self.write(TRACEBACK.replace("/home/user/acme/src/shop/views.py", path))
                self.assert_rejected("traceback.txt")

    def test_traceback_with_log_prefixes(self):
        for prefix in (
            "Jan  2 10:11:12 web gunicorn[123]: ",
            "2026-01-02T10:11:12.123456+00:00 app[web.1]: ",
            "2026-01-02T10:11:12.123456789Z ",
            "2026-01-02T10:11:12.123456789Z stderr F ",
            "web_1  | ",
            "[pod/web-0/app] ",
        ):
            with self.subTest(prefix):
                self.write("".join(prefix + line for line in TRACEBACK.splitlines(True)))
                self.assert_rejected("traceback.txt")

    def test_fix_in_traceback_disagrees(self):
        self.write(fix_in_traceback=False)
        self.assert_rejected("fix_in_traceback")
        self.write(expected_fix_locations=["src/shop/urls.py"])
        self.assert_rejected("fix_in_traceback")

    def test_paths_that_leave_the_checkout(self):
        for field in ("source_paths", "index_exclude", "expected_fix_locations"):
            for path in ("/etc", "../other", "src/../../other", r"src\..\..", ""):
                with self.subTest(field=field, path=path):
                    self.write(**{field: [path]})
                    self.assert_rejected(field)
        self.write(source_paths=["C:/src"])
        self.assert_rejected("source_paths")

    def test_real_fixtures_are_stored(self):
        self.assertNotEqual(load_fixtures(), [])

    def test_real_fixtures_cover_both_groups(self):
        # The fix is in a file the traceback names, or outside all of them.
        groups = {fixture.fix_in_traceback for fixture in load_fixtures()}
        self.assertEqual(groups, {True, False})

    def test_every_real_fixture_project_has_a_third_party_section(self):
        notices = (FIXTURES_DIR.parent / "THIRD_PARTY.md").read_text(encoding="utf-8")
        _, *sections = notices.split("\n## ")
        lines = {line for section in sections for line in section.splitlines()}
        for fixture in load_fixtures():
            with self.subTest(fixture.name):
                self.assertIn(f"- URL: {fixture.repo_url}", lines)
                project = fixture.repo_url.rpartition("/")[2]
                licenses = FIXTURES_DIR.parent / "licenses" / project
                self.assertTrue(any(licenses.glob("LICENSE*")), f"no license file in {licenses}")

    def test_every_real_fixture_is_valid(self):
        directories = sorted(path.name for path in FIXTURES_DIR.iterdir() if path.is_dir())
        self.assertEqual([fixture.name for fixture in load_fixtures()], directories)


class NamesFileTest(unittest.TestCase):

    def test_names_the_file(self):
        for text, path in (
            ('File "/srv/acme/src/shop/views.py", line 3', "src/shop/views.py"),
            # Installed, so without the src directory.
            ('File "/v/lib/python3.9/site-packages/shop/views.py", line 3', "src/shop/views.py"),
            # Deployed from a subdirectory of the repository.
            ('File "/app/shop/views.py", line 3', "backend/shop/views.py"),
            (r'File "C:\Program Files\acme\shop\views.py", line 3', "shop/views.py"),
            ('File "./manage.py", line 3', "manage.py"),
            ("In template /app/templates/shop/a.html, error at line 3", "templates/shop/a.html"),
            ("TemplateDoesNotExist: shop/a.html", "shop/templates/shop/a.html"),
        ):
            with self.subTest(text):
                self.assertTrue(names_file(text, path))

    def test_does_not_name_the_file(self):
        for text, path in (
            ('File "/srv/acme/shop/urls.py", line 3', "shop/views.py"),
            ('File "/srv/acme/blog/views.py", line 3', "shop/views.py"),
            # Another package's file with the same last two parts.
            ('File "/v/site-packages/django/forms/models.py", line 3', "shop/forms/models.py"),
            ('File "/usr/lib/python3.9/logging/config.py", line 3', "shop/logging/config.py"),
            ("ImportError: cannot import name 'x' from 'shop.views'", "shop/views.py"),
        ):
            with self.subTest(text):
                self.assertFalse(names_file(text, path))


DEBUG_PAGE_TRACEBACK = """\
Traceback (most recent call last):
  File "/srv/shop/cart.py", line 1, in get
    return items[key]

The above exception ('a') was the direct cause of the following exception:
  File "/srv/shop/views.py", line 3, in latest_order
    return order.title
           ^^^^^^^^^^^

  File "<frozen shop.orders>", in title

  File "/srv/shop/orders.py", line 9, in title
    raise ValueError(self)

Exception Type: ValueError at /orders/
Exception Value: a
"""


class ParseTracebackTest(unittest.TestCase):

    def parse(self, text):
        """The file, line, function and code of each frame, and the ending."""
        frames, ending = parse_traceback(text)
        return [frame[:4] for frame in frames], ending

    def test_a_standard_traceback(self):
        frames, ending = self.parse(TRACEBACK)
        self.assertEqual(frames, [
            (
                "/usr/lib/python3.12/site-packages/django/core/handlers/base.py",
                197,
                "_get_response",
                "response = wrapped_callback(request, *callback_args, **callback_kwargs)",
            ),
            ("/home/user/acme/src/shop/views.py", 3, "latest_order", "return order.title"),
        ])
        self.assertEqual(ending, "AttributeError: 'NoneType' object has no attribute 'title'\n")

    def test_the_debug_pages_copy_and_paste_view(self):
        frames, ending = self.parse(DEBUG_PAGE_TRACEBACK)
        self.assertEqual(frames, [
            ("/srv/shop/views.py", 3, "latest_order", "return order.title"),
            ("<frozen shop.orders>", 0, "title", ""),
            ("/srv/shop/orders.py", 9, "title", "raise ValueError(self)"),
        ])
        self.assertEqual(ending, "\nException Type: ValueError at /orders/\nException Value: a\n")

    def test_windows_paths_and_line_endings(self):
        path = r"C:\Program Files\acme\src\shop\views.py"
        text = TRACEBACK.replace("/home/user/acme/src/shop/views.py", path)
        for text in (text, text.replace("\n", "\r\n")):
            frames, _ = self.parse(text)
            self.assertEqual(frames[-1], (path, 3, "latest_order", "return order.title"))

    def test_function_names_that_are_not_identifiers(self):
        for name in ("<module>", "<listcomp>", "<genexpr>", "<lambda>"):
            with self.subTest(name):
                frames, _ = self.parse(TRACEBACK.replace("latest_order", name))
                self.assertEqual(frames[-1][2], name)

    def test_the_last_of_chained_exceptions(self):
        self.assertEqual(self.parse(ScrubTracebackTest.CHAINED), self.parse(TRACEBACK))

    def test_the_text_is_kept_whole(self):
        marks = "           ^^^^^^^^^^^\n  [Previous line repeated 9 more times]\n"
        text = TRACEBACK.replace("order.title\n", "order.title\n" + marks)
        for text in (TRACEBACK, text, TRACEBACK.replace("    return order.title\n", marks)):
            frames, ending = parse_traceback(text)
            self.assertEqual(len(frames), 2)
            header = text.partition("\n")[0] + "\n"
            self.assertEqual(header + "".join(frame.text for frame in frames) + ending, text)

    def test_a_repeated_frame_without_code(self):
        repeated = "  [Previous line repeated 9 more times]\n"
        frames, _ = self.parse(TRACEBACK.replace("    return order.title\n", repeated))
        self.assertEqual(frames[-1][3], "")

    def test_what_belongs_to_the_exception(self):
        frames = TRACEBACK.rpartition("AttributeError")[0]
        for ending in (
            # A syntax error's own location is not a frame.
            '  File "/srv/shop/urls.py", line 3\n    x = = 1\n        ^\nSyntaxError: invalid\n',
            # Nor is a frame that a message quotes.
            'RemoteError: x\n  File "/srv/shop/tasks.py", line 3, in run\n    y()\n',
        ):
            with self.subTest(ending):
                self.assertEqual(self.parse(frames + ending), (self.parse(TRACEBACK)[0], ending))

    def test_no_frames(self):
        with self.assertRaises(ValueError):
            parse_traceback("Traceback (most recent call last):\nValueError: x\n")


class LibraryFileTest(unittest.TestCase):

    def test_library_files(self):
        for path in (
            "/v/lib/python3.9/site-packages/django/forms/models.py",
            "/usr/lib/python3/dist-packages/django/forms/models.py",
            "/usr/lib/python3.9/logging/config.py",
            r"C:\Python39\Lib\site-packages\django\forms\models.py",
            r"C:\Users\user\AppData\Local\Programs\Python\Python39\lib\logging\config.py",
        ):
            with self.subTest(path):
                self.assertTrue(is_library_file(path))
                self.assertFalse(names_file(f'File "{path}", line 3', "shop/logging/config.py"))

    def test_other_files(self):
        for path in ("/srv/acme/shop/lib/views.py", r"C:\acme\python\lib\views.py", "<string>"):
            with self.subTest(path):
                self.assertFalse(is_library_file(path))


class ScrubTracebackTest(unittest.TestCase):

    CHAINED = """\
Traceback (most recent call last):
  File "/srv/shop/cart.py", line 1, in get
    return items[key]
KeyError: 'a'

During handling of the above exception, another exception occurred:

""" + TRACEBACK

    def test_a_plain_traceback_is_unchanged(self):
        self.assertEqual(scrub_traceback(TRACEBACK), TRACEBACK)

    def test_log_prefixes(self):
        # With a chained exception, for its blank lines.
        for prefix in (
            "Jan 12 10:11:{:02} web gunicorn[123]: ",
            "Jan  2 10:11:{:02} web python3: ",
            "2026-01-02T10:11:{:02}+0000 web gunicorn[123]: ",
            "2026-01-02T10:11:{:02}.123456+00:00 app[web.1]: ",
            "2026-01-02T10:11:{:02}.123456789Z ",
            "2026-01-02T10:11:{:02}.123456789Z stderr F ",
            "web_1  | ",
            "shop-web-1  | 2026-01-02T10:11:{:02}.123456789Z ",
            "[pod/web-0/app] ",
        ):
            lines = [prefix.format(n) + line for n, line in enumerate(self.CHAINED.split("\n"))]
            with self.subTest(prefix):
                self.assertEqual(scrub_traceback("\n".join(lines)), self.CHAINED)
                # Trailing spaces are easily lost on the way.
                stripped = "\n".join(line.rstrip() for line in lines)
                self.assertEqual(scrub_traceback(stripped), self.CHAINED)

    def test_a_message_that_looks_like_a_prefix_is_kept(self):
        traceback = TRACEBACK.rstrip() + ": x\nweb | 1 row\n2026-01-02 10:11:12 app: late\n"
        self.assertEqual(scrub_traceback(traceback), traceback)

    def test_home_directories(self):
        for path, scrubbed in (
            ("/home/jdoe/acme/shop/views.py", "/home/user/acme/shop/views.py"),
            ("/home/jane.doe-1/acme/shop/views.py", "/home/user/acme/shop/views.py"),
            ("/Users/jdoe/acme/shop/views.py", "/Users/user/acme/shop/views.py"),
            (r"C:\Users\jdoe\acme\shop\views.py", r"C:\Users\user\acme\shop\views.py"),
            (r"c:\users\Jane Doe\acme\shop\views.py", r"c:\users\user\acme\shop\views.py"),
            ("C:/Users/jdoe/acme/shop/views.py", "C:/Users/user/acme/shop/views.py"),
            ("/mnt/c/Users/Jane Doe/acme/views.py", "/mnt/c/Users/user/acme/views.py"),
        ):
            with self.subTest(path):
                before = TRACEBACK.replace("/home/user/acme/src/shop/views.py", path)
                after = TRACEBACK.replace("/home/user/acme/src/shop/views.py", scrubbed)
                self.assertNotEqual(before, TRACEBACK)
                self.assertEqual(scrub_traceback(before), after)

    def test_a_path_in_an_exception_message(self):
        before = r"FileNotFoundError: 'C:\\Users\\jdoe\\a.txt', '/home/jdoe/a.txt'"
        after = r"FileNotFoundError: 'C:\\Users\\user\\a.txt', '/home/user/a.txt'"
        header = TRACEBACK.rpartition("AttributeError")[0]
        self.assertEqual(scrub_traceback(header + before), header + after + "\n")

    def test_project_and_library_paths_are_unchanged(self):
        for path in (
            "/usr/lib/python3.12/site-packages/django/core/handlers/base.py",
            "/srv/acme/shop/views.py",
            # Projects with an app called "home" or "Users".
            "/srv/acme/home/templates/home/page.html",
            "/srv/acme/Users/views/list.py",
            r"D:\work\Users\views\list.py",
            "home/templates/home/page.html",
        ):
            with self.subTest(path):
                traceback = TRACEBACK.replace("/home/user/acme/src/shop/views.py", path)
                self.assertIn(path, traceback)
                self.assertEqual(scrub_traceback(traceback), traceback)

    def test_surrounding_issue_text(self):
        indented = "".join("    " + line for line in TRACEBACK.splitlines(True))
        for issue in (
            f"It fails:\n\n```python\n{TRACEBACK}```\nThe fix is obvious.\n",
            f"It fails:\n\n{TRACEBACK}\nThe fix is obvious.\n",
            f"It fails:\n\n{indented}\nThe fix is obvious.\n",
            f"ERROR Internal Server Error: /orders/\nERROR {TRACEBACK}\n{TRACEBACK}",
        ):
            for text in (issue, issue.replace("\n", "\r\n")):
                with self.subTest(text[:30]):
                    self.assertEqual(scrub_traceback(text), TRACEBACK)

    def test_chained_exceptions_and_long_messages_are_kept(self):
        traceback = self.CHAINED.rstrip() + "\nLINE 1: SELECT x\n               ^\n"
        self.assertEqual(scrub_traceback(f"Look:\n{traceback}\nThanks!"), traceback)

    def test_the_debug_pages_copy_and_paste_view(self):
        traceback = """\
Traceback (most recent call last):
  File "/srv/shop/cart.py", line 1, in get
    return items[key]

The above exception ('a') was the direct cause of the following exception:
  File "/srv/shop/views.py", line 3, in latest_order
    return order.title

  File "/srv/shop/views.py", line 9, in title
    raise ValueError(self)

Exception Type: ValueError at /orders/
Exception Value: a
"""
        page = f"Environment:\n\nRequest Method: GET\n\n{traceback}\n\nAny ideas?\n"
        self.assertEqual(scrub_traceback(page), traceback)

    def test_code_lines_without_their_indentation(self):
        for traceback, frames in (
            (TRACEBACK, 2),
            (self.CHAINED, 2),
            (DEBUG_PAGE_TRACEBACK, 3),
            # Code that reads like an exception.
            (TRACEBACK.replace("response = wrapped", "response: Response = wrapped"), 2),
            (TRACEBACK.replace("return order.title", "raise"), 2),
        ):
            with self.subTest(traceback):
                unindented = re.sub(r"(?m)^ {4}(?=\S)", "", traceback)
                self.assertNotEqual(unindented, traceback)
                self.assertEqual(scrub_traceback(f"It fails:\n\n{unindented}\nThanks!"), traceback)
                self.assertEqual(scrub_traceback(traceback), traceback)
                self.assertEqual(len(parse_traceback(traceback).frames), frames)

    def test_an_exception_after_a_frame_without_source_is_not_code(self):
        frames = TRACEBACK.rpartition("AttributeError")[0]
        for ending in (
            '  File "<frozen importlib._bootstrap>", line 984, in _find\nImportError: No x\n',
            '  File "db/protocol.pyx", line 168, in query\ndb.errors.QueryError: No x\nDETAIL: y\n',
            '  File "db/protocol.pyx", line 168, in query\nKeyError\n',
        ):
            with self.subTest(ending):
                self.assertEqual(scrub_traceback(frames + ending), frames + ending)

    def test_text_without_a_traceback(self):
        with self.assertRaises(ValueError):
            scrub_traceback("It says Traceback (most recent call last) and then nothing.")


VIEWS = """\
def latest_order(request):
    order = find_latest_order(request)
    return order.title
"""


class SourceRepositoryTestCase(unittest.TestCase):
    """A git repository to fetch from, addressed by a file URL."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.checkouts_dir = self.tmp / "checkouts"
        self.source = self.tmp / "shop"
        self.source.mkdir()
        self.repo_url = self.source.as_uri()
        self.git("init", "--quiet")
        self.write("src/shop/views.py", VIEWS)
        self.sha = self.commit()

    def git(self, *args):
        # None of the user's or the calling hook's settings, such as signing.
        env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for role in ("AUTHOR", "COMMITTER"):
            env.update({f"GIT_{role}_NAME": "Test", f"GIT_{role}_EMAIL": "test@example.com"})
        return subprocess.run(
            ["git", "-C", str(self.source), *args],
            env=env, check=True, stdout=subprocess.PIPE, universal_newlines=True,
        ).stdout.strip()

    def write(self, path, text):
        path = self.source / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "--quiet", "--message=x")
        return self.git("rev-parse", "HEAD")

    def fetch(self, sha=None):
        return fetch_source(self.repo_url, sha or self.sha, self.checkouts_dir)


class FetchTest(SourceRepositoryTestCase):

    def test_first_call_fetches_that_commit_without_history(self):
        self.write("src/shop/views.py", "second")
        second = self.commit()
        self.write("src/shop/views.py", "third")
        self.commit()
        checkout = self.fetch(second)
        self.assertEqual((checkout / "src/shop/views.py").read_text(encoding="utf-8"), "second")
        history = subprocess.run(
            ["git", "-C", str(checkout), "log", "--all", "--format=%H"],
            check=True, stdout=subprocess.PIPE, universal_newlines=True,
        ).stdout
        self.assertEqual(history.split(), [second])

    def test_second_call_reuses_the_checkout(self):
        checkout = self.fetch()
        self.source.rename(self.tmp / "gone")
        self.assertEqual(self.fetch(), checkout)

    def test_a_wrong_hash_fails_and_leaves_nothing_behind(self):
        with self.assertRaises(FetchError):
            self.fetch("0" * 40)
        self.assertEqual(list(self.checkouts_dir.iterdir()), [])

    def test_a_hash_of_something_other_than_the_commit_fails(self):
        self.git("tag", "--annotate", "--message=x", "v1")
        with self.assertRaisesRegex(FetchError, f"is at {self.sha}"):
            self.fetch(self.git("rev-parse", "v1"))

    def test_a_reused_checkout_at_another_commit_fails(self):
        checkout = self.fetch()
        self.write("src/shop/views.py", "second")
        second = self.commit()
        checkout.rename(checkout.with_name(checkout.name.replace(self.sha, second)))
        with self.assertRaisesRegex(FetchError, f"is at {self.sha}"):
            self.fetch(second)

    def test_the_checkout_is_not_importable(self):
        before = list(sys.path)
        checkout = self.fetch()
        self.assertEqual(sys.path, before)
        self.assertFalse([path for path in sys.path if str(checkout) in path])

    def test_hooks_do_not_run(self):
        ran = self.tmp / "ran"
        hook = f"#!/bin/sh\ntouch '{ran}'\n"
        # One in the source repository itself, and one in its tree, which a
        # relative core.hooksPath in the user's configuration would find.
        for path in (".git/hooks/post-checkout", ".githooks/post-checkout"):
            self.write(path, hook).chmod(0o755)
        config = self.tmp / "gitconfig"
        config.write_text("[core]\n\thooksPath = .githooks\n", encoding="utf-8")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            checkout = self.fetch(self.commit())
        self.assertTrue((checkout / ".githooks/post-checkout").is_file())
        self.assertFalse(ran.exists())

    def test_submodules_are_not_initialised(self):
        self.write(".gitmodules", f'[submodule "lib"]\n\tpath = lib\n\turl = {self.repo_url}\n')
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.sha},lib")
        self.git("add", ".gitmodules")
        self.git("commit", "--quiet", "--message=x")
        checkout = self.fetch(self.git("rev-parse", "HEAD"))
        self.assertEqual(list((checkout / "lib").iterdir()), [])

    def test_links_are_not_followed_out_of_the_checkout(self):
        secret = self.tmp / "secret.py"
        secret.write_text("SECRET", encoding="utf-8")
        os.symlink(secret, self.source / "src/shop/link.py")
        checkout = self.fetch(self.commit())
        self.assertFalse((checkout / "src/shop/link.py").is_symlink())
        self.assertNotIn("SECRET", (checkout / "src/shop/link.py").read_text(encoding="utf-8"))

    def test_a_calling_git_hook_does_not_redirect_it(self):
        with patch.dict(os.environ, {"GIT_DIR": str(self.source / ".git")}):
            checkout = self.fetch()
        self.assertTrue((checkout / ".git").is_dir())

    def test_checkouts_are_ignored_and_outside_the_fixtures(self):
        self.assertNotIn(FIXTURES_DIR, [CHECKOUTS_DIR, *CHECKOUTS_DIR.parents])
        gitignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("evals/real_world/checkouts/", gitignore.splitlines())


class AuditTest(SourceRepositoryTestCase):

    LEAK = "# return render_empty_order_page(request)\n"
    HINT = "# See https://github.com/acme/shop/issues/4321\n"

    def fixture(self, **changes):
        values = {**FIXTURE, "traceback": TRACEBACK, "fix_diff": FIX_DIFF, **changes}
        return RealWorldFixture(**{**values, "repo_url": self.repo_url})

    def audit(self, **changes):
        """The (kind, where) of each finding, with everything in the source
        repository committed.
        """
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "--message=x")
        checkout = self.fetch(self.git("rev-parse", "HEAD"))
        return [finding[:2] for finding in audit.audit(self.fixture(**changes), checkout)]

    def test_a_clean_source(self):
        self.assertEqual(self.audit(), [])

    def test_a_planted_fix_line_is_a_leak(self):
        self.write("src/shop/notes.txt", "one\n" + self.LEAK)
        self.assertEqual(self.audit(), [("LEAK", "src/shop/notes.txt:2")])

    def test_the_fix_commits_hash_is_a_leak(self):
        self.write("src/shop/a.txt", "backport of bbbbbbb\nnot this: bbbbbb bbbbbbbc\n")
        self.write("src/shop/b.txt", "b" * 40)
        self.assertEqual(
            self.audit(), [("LEAK", "src/shop/a.txt:1"), ("LEAK", "src/shop/b.txt:1")]
        )

    def test_directories_that_are_not_indexed(self):
        self.write("src/shop/tests/test_views.py", self.LEAK)
        self.assertEqual(self.audit(), [])
        leak = ("LEAK", "src/shop/tests/test_views.py:1")
        self.assertEqual(self.audit(index_exclude_dirs=("migrations",)), [leak])
        # Only directories, not files of the same name.
        self.write("src/shop/static", self.LEAK)
        self.assertEqual(self.audit(), [("LEAK", "src/shop/static:1")])

    def test_a_reference_to_the_issue_or_fix_is_a_hint(self):
        references = (
            "#4321", "GH-4330", "issue 4321", "test_issue_4321_empty", "bug #4321",
            "https://github.com/acme/shop/pull/4330", "https://github.com/acme/shop/issues/4321#x",
        )
        self.write("src/shop/hints.txt", "\n".join(references))
        self.assertEqual(
            self.audit(),
            [("HINT", f"src/shop/hints.txt:{n}") for n in range(1, len(references) + 1)],
        )

    def test_other_numbers_are_not_hints(self):
        self.write("src/shop/a.txt", "#43210\n#14321\nport 4321\n#4321ab\nexpr4321\n")
        self.assertEqual(self.audit(), [])

    def test_index_exclude_silences_both(self):
        self.write("src/shop/docs/notes.txt", self.LEAK + self.HINT)
        self.assertEqual([kind for kind, _ in self.audit()], ["LEAK", "HINT"])
        for pattern in ("src/shop/docs/notes.txt", "src/shop/docs/*", "*.txt"):
            with self.subTest(pattern):
                self.assertEqual(self.audit(index_exclude=(pattern,)), [])

    def test_only_source_paths_are_scanned(self):
        self.write("docs/notes.txt", self.LEAK)
        self.assertEqual(self.audit(), [])
        self.assertEqual(self.audit(source_paths=(".",)), [("LEAK", "docs/notes.txt:1")])

    def test_short_and_bracket_only_lines_are_ignored(self):
        diff = FIX_DIFF.replace("if order is None:", ")" * 30).replace(
            "return render_empty_order_page(request)", "return None"
        )
        self.write("src/shop/a.py", ")" * 30 + "\nreturn None\n")
        self.assertEqual(self.audit(fix_diff=diff), [])

    def test_code_the_fix_only_indents_is_not_a_leak(self):
        self.write("src/shop/views.py", VIEWS.replace("title", "customer.full_name"))
        diff = """\
--- a/src/shop/views.py
+++ b/src/shop/views.py
@@ -1,3 +1,4 @@
 def latest_order(request):
     order = find_latest_order(request)
-    return order.customer.full_name
+    if order:
+        return order.customer.full_name
"""
        traceback = TRACEBACK.replace("order.title", "order.customer.full_name")
        self.assertEqual(self.audit(fix_diff=diff, traceback=traceback), [])

    def test_a_diff_that_does_not_apply_fails(self):
        wrong_context = FIX_DIFF.replace("find_latest_order", "find_first_order")
        for diff in (wrong_context, ""):
            with self.subTest(diff[:10]):
                self.assertEqual(self.audit(fix_diff=diff), [("INVALID", "fix.diff")])

    def test_fix_locations(self):
        self.write("src/shop/models.py", "class Order:\n    def total(self):\n        pass\n")
        self.write("src/shop/a.html", "")
        models = "src/shop/models.py"
        for location in (models, f"{models}:Order", f"{models}:total", f"{models}:Order.total",
                         "src/shop/a.html"):
            with self.subTest(location):
                self.assertEqual(self.audit(expected_fix_locations=(location,)), [])
        for location in ("src/shop/gone.py", "src/shop", f"{models}:tot", f"{models}:total.Order",
                         "src/shop/a.html:block"):
            with self.subTest(location):
                self.assertEqual(
                    self.audit(expected_fix_locations=(location,)),
                    [("INVALID", "expected_fix_locations")],
                )

    def test_diff_lines(self):
        diff = """\
--- a/one.txt
+++ b/one.txt
@@ -1 +1,2 @@
--- old
+++ new
+second
\\ No newline at end of file
--- a/two.txt
+++ b/two.txt
@@ -4,2 +4,0 @@ context
-third

"""
        self.assertEqual(audit.diff_lines(diff), ({"++ new", "second"}, {"-- old", "third"}))

    def test_a_missing_source_path_fails(self):
        self.assertEqual(self.audit(source_paths=("src/shpo",)), [("INVALID", "source_paths")])

    def run_main(self, *options, **changes):
        """main()'s exit code and output. The loader only accepts GitHub URLs,
        so it is replaced.
        """
        output = io.StringIO()
        with patch.object(audit, "load_fixture", return_value=self.fixture(**changes)), \
                contextlib.redirect_stdout(output):
            code = audit.main(["acme_no_orders", *options], checkouts_dir=self.checkouts_dir)
        return code, output.getvalue()

    def test_exit_codes(self):
        self.assertEqual(self.run_main(pre_fix_sha=self.sha)[0], 0)
        self.write("src/shop/hint.txt", self.HINT)
        code, output = self.run_main(pre_fix_sha=self.commit())
        self.assertEqual(code, 0)
        self.assertIn("HINT src/shop/hint.txt:1: ", output)
        self.write("src/shop/leak.txt", self.LEAK)
        code, output = self.run_main(pre_fix_sha=self.commit())
        self.assertEqual(code, 1)
        self.assertIn("LEAK src/shop/leak.txt:1: ", output)
        self.assertEqual(self.run_main(pre_fix_sha=self.sha, fix_diff="")[0], 1)

    IMPORT = "from shop.pages import render_empty_order_page"
    RETURN = "return render_empty_order_page(request)"
    TWO_LINE_DIFF = """\
--- a/src/shop/views.py
+++ b/src/shop/views.py
@@ -1,3 +1,7 @@
+from shop.pages import render_empty_order_page
+
 def latest_order(request):
     order = find_latest_order(request)
+    if order is None:
+        return render_empty_order_page(request)
     return order.title
"""

    def run_realistic(self, *realistic_lines, options=(), **changes):
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "--message=x")
        return self.run_main(
            *options,
            pre_fix_sha=self.git("rev-parse", "HEAD"),
            fix_diff=self.TWO_LINE_DIFF,
            realistic_lines=realistic_lines,
            **changes,
        )

    def test_a_realistic_line_does_not_fail(self):
        self.write("src/shop/other.py", self.IMPORT + "\n")
        code, output = self.run_realistic(self.IMPORT)
        self.assertEqual(code, 0)
        self.assertIn("REALISTIC src/shop/other.py:1: ", output)
        self.assertNotIn("LEAK", output)

    def test_an_unlisted_line_still_fails(self):
        self.write("src/shop/other.py", self.IMPORT + "\n# " + self.RETURN + "\n")
        code, output = self.run_realistic(self.IMPORT)
        self.assertEqual(code, 1)
        self.assertIn("REALISTIC src/shop/other.py:1: ", output)
        self.assertIn("LEAK src/shop/other.py:2: ", output)

    def test_a_source_line_that_is_a_leak_anyway_is_not_realistic(self):
        self.write("src/shop/a.py", f"# {self.IMPORT}; {self.RETURN}\n")
        self.write("src/shop/b.py", f"{self.IMPORT}  # {'b' * 40}\n")
        code, output = self.run_realistic(self.IMPORT)
        self.assertEqual(code, 1)
        self.assertNotIn("REALISTIC", output)
        self.assertNotIn("INVALID", output)
        self.assertIn("LEAK src/shop/a.py:1: has a line the fix adds: " + self.RETURN, output)
        self.assertIn("LEAK src/shop/b.py:1: has the fix commit's hash: ", output)

    def test_a_realistic_line_that_matches_nothing_is_invalid(self):
        self.write("src/shop/other.py", self.IMPORT + "\n")
        for stale, changes in (
            (self.RETURN, {}),
            # Too short to be searched for.
            ("if order is None:", {}),
            # Only in a file that is not indexed.
            (self.IMPORT, {"index_exclude": ["src/shop/other.py"]}),
        ):
            with self.subTest(stale):
                code, output = self.run_realistic(stale, **changes)
                self.assertEqual(code, 1)
                self.assertIn("INVALID realistic_lines: ", output)
                self.assertIn(stale, output)

    def test_findings_in_many_places_are_printed_once(self):
        for name in "abcde":
            self.write(f"src/shop/{name}.py", self.IMPORT + "\n")
        self.write("src/shop/few.py", f"# {self.RETURN}\n" * 3)
        code, output = self.run_realistic()
        self.assertEqual(code, 1)
        self.assertIn(
            f"LEAK 5 places: has a line the fix adds: {self.IMPORT}\n"
            "  src/shop/a.py:1\n  src/shop/b.py:1\n  src/shop/c.py:1\n"
            "  and 2 more (--verbose lists them)\n",
            output,
        )
        self.assertEqual(output.count(self.IMPORT), 1)
        self.assertNotIn("src/shop/d.py", output)
        # Three places or fewer are printed one to a line, as before.
        self.assertEqual(output.count("LEAK src/shop/few.py:"), 3)
        self.assertIn(": 8 finding(s) in ", output)

    def test_long_added_lines_are_grouped_by_the_whole_line(self):
        first, second = (f"value = '{'x' * 250}{end}'" for end in "ab")
        diff = FIX_DIFF.replace("+1,5 @@", "+1,7 @@").replace(
            "     return order.title", f"+    {first}\n+    {second}\n     return order.title"
        )
        for name in "ab":
            self.write(f"src/shop/{name}.py", f"{first}\n{second}\n")
        code, output = self.run_main(pre_fix_sha=self.commit(), fix_diff=diff)
        self.assertEqual(code, 1)
        # Two lines in two places each, not one line in four.
        self.assertNotIn("4 places", output)
        self.assertIn(second, output)

    def test_verbose_lists_every_place(self):
        for name in "abcde":
            self.write(f"src/shop/{name}.py", self.IMPORT + "\n")
        code, output = self.run_realistic(self.IMPORT, options=["--verbose"])
        self.assertEqual(code, 0)
        self.assertIn("REALISTIC 5 places: ", output)
        for name in "abcde":
            self.assertIn(f"  src/shop/{name}.py:1\n", output)
        self.assertNotIn("more (--verbose", output)

    def test_the_tracebacks_last_line_comes_first(self):
        self.write("src/shop/leak.txt", self.LEAK)
        traceback = TRACEBACK + "[INFO] worker restarted\n\n   \n"
        code, output = self.run_main(pre_fix_sha=self.commit(), traceback=traceback)
        self.assertEqual(code, 1)
        first, second = output.splitlines()[:2]
        self.assertEqual(first, "traceback.txt ends with: [INFO] worker restarted")
        self.assertTrue(second.startswith("LEAK "), second)

    def test_line_drift_is_shown_and_does_not_fail(self):
        code, output = self.run_main(pre_fix_sha=self.sha)
        self.assertEqual(code, 0)
        summary = "1 of 2 frames are in the project; 1 of 1 recorded lines match its source"
        self.assertEqual(output.splitlines()[-1], summary)
        outer = '  File "/home/user/acme/src/shop/views.py", line 1, in get\n    return x\n'
        header, _, frames = TRACEBACK.partition("\n")
        traceback = f"{header}\n{outer}{frames}"
        code, output = self.run_main(pre_fix_sha=self.sha, traceback=traceback)
        self.assertEqual(code, 0)
        self.assertIn("DRIFT src/shop/views.py:1: the traceback has 'return x', ", output)
        self.assertNotIn("INVALID", output)

    def test_drift_of_the_innermost_project_frame_fails(self):
        # Not the innermost frame of all, which is a library's.
        library = '  File "/v/lib/python3.9/site-packages/django/x.py", line 1, in f\n    y\n'
        frames, exception, message = TRACEBACK.partition("AttributeError")
        traceback = frames.replace("line 3", "line 2") + library + exception + message
        code, output = self.run_main(pre_fix_sha=self.sha, traceback=traceback)
        self.assertEqual(code, 1)
        self.assertRegex(
            output,
            r"INVALID src/shop/views\.py:2: .* has 'return order\.title', "
            r"the source 'order = find_latest_order\(request\)'",
        )
        self.assertNotIn("DRIFT", output)

    def test_an_innermost_line_that_cannot_be_checked_does_not_fail(self):
        for traceback, line in (
            (TRACEBACK.replace("/shop/views.py", "/shop/other.py"), "UNCHECKED no frame is in "),
            (
                # The line of an outer frame does not count, and has drifted.
                TRACEBACK.replace("line 3", "line 1").replace("AttributeError", (
                    '  File "/home/user/acme/src/shop/views.py", line 2, in title\nAttributeError'
                )),
                "UNCHECKED src/shop/views.py:2: ",
            ),
        ):
            with self.subTest(line):
                code, output = self.run_main(pre_fix_sha=self.sha, traceback=traceback)
                self.assertEqual(code, 0)
                self.assertIn("\n" + line, output)

    def test_run_as_a_script(self):
        result = subprocess.run(
            [sys.executable, audit.__file__, "no_such_fixture"],
            cwd=self.tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stderr.strip(), "no_such_fixture: fixture.json: missing")
