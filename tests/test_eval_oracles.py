"""Tests for the per-fixture oracles (evals/oracles.py), the hand-written
fixes that check them (evals/oracle_fixes.py) and the runner that applies a
fix to a copy of the fixture app (evals/oracle_runner.py).

No network and no API calls: the fixture app runs in subprocesses, against
SQLite, with the explain_errors middleware removed.
"""
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from evals.fixtures import FIXTURES
from evals.oracle_fixes import FIXES, URLS, VIEWS, Edit
from evals.oracle_runner import (
    FIXTURE_APP_DIR,
    TIMEOUT_SECONDS,
    EditError,
    apply_edits,
    check_syntax,
    fixture_app_digest,
    fixture_app_sources,
    run_oracle,
)
from evals.oracles import ORACLES

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FIXTURE_APP_SHA256 = "9dd875a1b649b258a39eaaee29a12cea3cd75bfec6f42c808fae810c3ef3f624"

# Lines a known-good fix adds that the fixture app already contains as
# ordinary code: a lookup used by sibling views, and a bare keyword.
# evals/METHODOLOGY.md allows these.
REALISTIC_LINES = {"post = get_object_or_404(Post, slug=slug)", "try:"}

# Fixes that stop the exception but get the behavior wrong. Each one passes a
# check that only looks at the seeded rows.
WRONG_FIXES = {
    "none_attribute": [
        Edit(VIEWS, "filter(published_at__isnull=False).order_by", "order_by"),
    ],
    "bad_lookup": [
        Edit(VIEWS, "filter(post_count__gt=1)", "filter(posts__isnull=False).distinct()"),
    ],
    "missing_fk": [
        Edit(
            VIEWS,
            "        body=latest.body,\n",
            "        body=latest.body,\n        author=Author.objects.first(),\n",
        ),
    ],
    "missing_tag_library": [
        Edit("blog/templates/blog/post_timeago.html", "{% load humanize %}\n", ""),
        Edit("blog/templates/blog/post_timeago.html", "{{ post.published_at|naturaltime }}", ""),
    ],
    "unclosed_tag": [
        Edit("blog/templates/blog/post_archive.html", "{% else %}", "{% endif %}"),
    ],
}


def _fixture_app_sources():
    """{relative path: bytes} for the app's own files, without what running
    the harness leaves behind (all of it gitignored).
    """
    return {
        path: content
        for path, content in _fixture_app_files().items()
        if "__pycache__" not in path and not path.endswith(".sqlite3")
        and ".eval_rag_index.db" not in path
    }


def _fixture_app_files():
    return {
        path.relative_to(FIXTURE_APP_DIR).as_posix(): path.read_bytes()
        for path in sorted(FIXTURE_APP_DIR.rglob("*"))
        if path.is_file()
    }


def _is_running(pid):
    """False for a zombie: it has exited and only waits to be reaped."""
    stat = subprocess.run(["ps", "-o", "stat=", "-p", pid], capture_output=True, text=True).stdout
    return bool(stat.strip()) and not stat.startswith("Z")


def _still_running(pids, seconds=2):
    """The `pids` that have not exited after `seconds`: a killed process can
    take a moment to go.
    """
    deadline = time.monotonic() + seconds
    while any(map(_is_running, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return [pid for pid in pids if _is_running(pid)]


class OracleRegistryTest(unittest.TestCase):

    def test_oracles_and_fixes_cover_exactly_the_fixtures(self):
        names = {fixture.name for fixture in FIXTURES}
        self.assertEqual(set(ORACLES), names)
        self.assertEqual(set(FIXES), names)


class OracleValidityTest(unittest.TestCase):
    """The 46 checks: every oracle fails the unpatched app, passes the
    known-good fix and fails the swallow fix, and one passes an alternative.
    """

    @classmethod
    def setUpClass(cls):
        proc = subprocess.run(
            [sys.executable, "-m", "tests._eval_oracle_batch_runner"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stdout + proc.stderr)
        cls.report = json.loads(proc.stdout.strip().splitlines()[-1])

    def test_unpatched_app_fails_with_the_fixtures_own_exception(self):
        for fixture in FIXTURES:
            with self.subTest(fixture=fixture.name):
                passed, reason = self.report[fixture.name]["unpatched"]
                self.assertFalse(passed, reason)
                self.assertIn("HTTP 500", reason)
                self.assertIn(fixture.expected_exception, reason)

    def test_known_good_fix_passes(self):
        for fixture in FIXTURES:
            with self.subTest(fixture=fixture.name):
                passed, reason = self.report[fixture.name]["known_good"]
                self.assertTrue(passed, reason)

    def test_alternative_fix_passes(self):
        variants = {
            name: checks["alternative"]
            for name, checks in self.report.items()
            if "alternative" in checks
        }
        self.assertEqual(list(variants), ["unexpected_kwarg"])
        passed, reason = variants["unexpected_kwarg"]
        self.assertTrue(passed, reason)

    def test_swallow_fix_fails_on_its_empty_200(self):
        for fixture in FIXTURES:
            with self.subTest(fixture=fixture.name):
                passed, reason = self.report[fixture.name]["swallow"]
                self.assertFalse(passed, reason)
                # Not a crash or a 500: the exception really was swallowed.
                self.assertIn("HTTP 200 with an empty body", reason)


class WrongFixTest(unittest.TestCase):

    def test_fix_with_the_wrong_behavior_fails(self):
        for name, edits in WRONG_FIXES.items():
            with self.subTest(fixture=name):
                passed, reason = run_oracle(name, edits)
                self.assertFalse(passed, reason)
                # The page rendered; the oracle objected to what it says.
                self.assertIn("HTTP 200 with body", reason)

    def test_deleting_the_route_of_unexpected_kwarg_fails(self):
        route = (
            "    path(\n"
            '        "posts/<int:post_id>/preview/<int:revision>/",\n'
            "        views.post_preview,\n"
            '        name="post-preview",\n'
            "    ),\n"
        )
        passed, reason = run_oracle("unexpected_kwarg", [Edit(URLS, route, "")])
        self.assertFalse(passed, reason)
        self.assertIn("GET /posts/1/preview/: expected 200 with 'Hello World', got HTTP 404", reason)


class LeakageGuardTest(unittest.TestCase):

    def test_fixture_app_is_unchanged(self):
        digest = hashlib.sha256()
        for path, content in _fixture_app_sources().items():
            digest.update(path.encode("utf-8") + b"\0")
            digest.update(content.replace(b"\r\n", b"\n") + b"\0")
        self.assertEqual(
            digest.hexdigest(),
            FIXTURE_APP_SHA256,
            "evals/fixture_app/ changed. If that is intended, check that no known-good "
            "fix leaked into it and that the oracles still hold, then update the digest.",
        )

    def test_known_good_fixes_do_not_appear_in_the_fixture_app(self):
        sources = {
            path: content.decode("utf-8") for path, content in _fixture_app_sources().items()
        }
        for name, fixes in FIXES.items():
            for edit in [*fixes.known_good, *fixes.alternative]:
                old_lines = {line.strip() for line in edit.old.splitlines()}
                new_lines = {line.strip() for line in edit.new.splitlines()}
                # Line by line too, so a fix quoted in a comment is caught
                # without the lines around it. The lookahead keeps
                # "import csv" from matching the fixture's own "import csvv".
                for text in {edit.new} | (new_lines - old_lines - REALISTIC_LINES):
                    leak = re.compile(re.escape(text) + r"(?!\w)")
                    for path, source in sources.items():
                        with self.subTest(fixture=name, path=path, text=text):
                            self.assertIsNone(leak.search(source), "fix text found")


class FixtureAppDigestTest(unittest.TestCase):

    def test_matches_the_recorded_digest(self):
        self.assertEqual(fixture_app_digest(), FIXTURE_APP_SHA256)
        self.assertEqual(fixture_app_sources(), _fixture_app_sources())

    def test_depends_on_the_source_and_not_on_generated_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp)
            (app_dir / "blog" / "__pycache__").mkdir(parents=True)
            (app_dir / "blog" / "views.py").write_bytes(b"one\ntwo\n")
            with patch("evals.oracle_runner.FIXTURE_APP_DIR", app_dir):
                before = fixture_app_digest()
                for path in ("blog/__pycache__/v.pyc", "x.sqlite3", ".eval_rag_index.db-wal"):
                    (app_dir / path).write_bytes(b"x")
                self.assertEqual(list(fixture_app_sources()), ["blog/views.py"])
                (app_dir / "blog" / "views.py").write_bytes(b"one\r\ntwo\r\n")
                self.assertEqual(fixture_app_digest(), before)
                (app_dir / "blog" / "views.py").write_bytes(b"one\n")
                self.assertNotEqual(fixture_app_digest(), before)


class ApplyEditsTest(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.app_dir = Path(tmp.name) / "app"
        self.app_dir.mkdir()
        self.file = self.app_dir / "a.py"
        self.file.write_bytes(b"one\r\ntwo\ntwo\naaa\n")

    def test_replaces_one_match_and_keeps_line_endings(self):
        apply_edits(self.app_dir, [Edit("a.py", "one", "1"), Edit("a.py", "1\r\n", "uno\r\n")])
        self.assertEqual(self.file.read_bytes(), b"uno\r\ntwo\ntwo\naaa\n")

    def test_edit_that_does_not_match_exactly_once_raises(self):
        # "aa" occurs twice in "aaa", overlapping.
        for old in ("three", "two", "aa", ""):
            with self.subTest(old=old):
                with self.assertRaises(EditError):
                    apply_edits(self.app_dir, [Edit("a.py", old, "x")])
                self.assertEqual(self.file.read_bytes(), b"one\r\ntwo\ntwo\naaa\n")

    def test_path_that_is_missing_or_outside_the_app_raises(self):
        outside = self.app_dir.parent / "outside.py"
        outside.write_text("one")
        for path in ("missing.py", "../outside.py", str(outside)):
            with self.subTest(path=path):
                with self.assertRaises(EditError):
                    apply_edits(self.app_dir, [Edit(path, "one", "x")])
        self.assertEqual(outside.read_text(), "one")


class CheckSyntaxTest(unittest.TestCase):

    LINE = "import csvv\n"

    def test_reports_each_edited_python_file_after_all_edits(self):
        edits = [
            Edit(VIEWS, self.LINE, "import (\n"),  # broken, then mended by the next edit
            Edit(VIEWS, "import (\n", "import csv\n"),
            Edit("seed.py", "def seed():", "def seed(:"),
            Edit("blog/templates/blog/post_timeago.html", "{% load humanize %}", "{% load ("),
        ]
        self.assertEqual(check_syntax(edits), {VIEWS: True, "seed.py": False})

    def test_text_the_parser_gives_up_on_does_not_parse(self):
        for value in ("'\0'", "-" * 100_000 + "1"):
            with self.subTest(value=value[:10]):
                edit = Edit(VIEWS, self.LINE, f"x = {value}\n")
                self.assertEqual(check_syntax([edit]), {VIEWS: False})
        # Python 3.9 and 3.10 accept this one; later versions raise RecursionError.
        edit = Edit(VIEWS, self.LINE, "x = " + "a." * 100_000 + "b\n")
        self.assertIn(check_syntax([edit]), ({VIEWS: False}, {VIEWS: True}))

    def test_nothing_is_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran"
            code = f"open({str(marker)!r}, 'w').close()\n"
            self.assertEqual(check_syntax([Edit(VIEWS, self.LINE, code)]), {VIEWS: True})
            self.assertFalse(marker.exists())

    def test_edit_that_does_not_apply_raises(self):
        with self.assertRaises(EditError):
            check_syntax([Edit(VIEWS, "no such text", "x")])


class OracleRunnerTest(unittest.TestCase):

    VIEW_LINE = '    name = request.GET.get("name", "Grace Hopper")\n'

    def _run_with_view_code(self, code, **kwargs):
        """Run the non_unique_get oracle with `code` at the top of its view."""
        return run_oracle(
            "non_unique_get", [Edit(VIEWS, self.VIEW_LINE, code + self.VIEW_LINE)], **kwargs
        )

    def test_edit_that_does_not_match_exactly_once_raises(self):
        for old in ("no such text", "return render("):
            with self.subTest(old=old):
                with self.assertRaises(EditError):
                    run_oracle("bad_lookup", [Edit(VIEWS, old, "x")])

    def test_app_that_outlives_the_timeout_is_a_failed_oracle(self):
        self.assertEqual(TIMEOUT_SECONDS, 30)
        passed, reason = self._run_with_view_code(
            "    import time\n    time.sleep(60)\n", timeout=3
        )
        self.assertFalse(passed)
        self.assertEqual(reason, "timed out after 3 seconds")

    @unittest.skipIf(os.name == "nt", "the runner has no process group to stop on Windows")
    def test_processes_the_app_started_do_not_outlive_the_run(self):
        # An empty environment leaves only the process group to find it by.
        children = ['subprocess.Popen(["sleep", "60"], env={})']
        if sys.platform == "linux":
            # Outside the process group, so only its environment gives it away.
            children.append('subprocess.Popen(["sleep", "60"], start_new_session=True)')
        endings = {
            "timeout": ("    import time\n    time.sleep(60)\n", "timed out after 5 seconds"),
            "normal exit": ("", "HTTP 500"),
        }
        for ending, (code, expected_reason) in endings.items():
            with self.subTest(ending=ending), tempfile.TemporaryDirectory() as tmp:
                pid_file = Path(tmp) / "pids"
                passed, reason = self._run_with_view_code(
                    "    import subprocess\n"
                    f"    children = [{', '.join(children)}]\n"
                    f'    with open({str(pid_file)!r}, "w") as pid_file:\n'
                    "        print(*[child.pid for child in children], file=pid_file)\n"
                    + code,
                    timeout=5 if ending == "timeout" else TIMEOUT_SECONDS,
                )
                pids = pid_file.read_text().split()
                running = _still_running(pids)
                for pid in running:
                    os.kill(int(pid), signal.SIGKILL)
                self.assertFalse(passed)
                self.assertIn(expected_reason, reason)
                self.assertEqual(len(pids), len(children))
                self.assertEqual(running, [])

    def test_app_that_crashes_is_a_failed_oracle(self):
        passed, reason = run_oracle(
            "bad_lookup", [Edit("blog/models.py", "class Author(models.Model):", "class Author(")]
        )
        self.assertFalse(passed)
        self.assertIn("crashed with exit code 1: SyntaxError", reason)

        passed, reason = self._run_with_view_code("    import os\n    os._exit(0)\n")
        self.assertFalse(passed)
        self.assertIn("crashed with exit code 0", reason)

    def _run_with_result_file(self, written):
        """Run an oracle whose view writes `written` as the result file, then exits."""
        return self._run_with_view_code(
            "    import os, sys\n"
            '    with open(sys.argv[3], "w") as result_file:\n'
            f"        result_file.write({written!r})\n"
            "    os._exit(0)\n"
        )

    def test_result_file_of_the_wrong_shape_is_a_failed_oracle(self):
        for written in (
            "{}",
            "[true]",
            '{"a": 1, "b": 2}',
            '[true, "ok"]',
            "not json",
            "[" * 100_000,
        ):
            with self.subTest(written=written[:20]):
                passed, reason = self._run_with_result_file(written)
                self.assertIs(passed, False)
                self.assertIn("crashed with exit code 0", reason)

    def test_result_file_with_a_wrong_nonce_is_a_failed_oracle(self):
        passed, reason = self._run_with_result_file(
            '{"nonce": "0123456789abcdef0123456789abcdef", "passed": true, "reason": "ok"}'
        )
        self.assertIs(passed, False)
        self.assertIn("crashed with exit code 0", reason)

    def test_result_file_with_the_right_nonce_still_needs_the_exact_shape(self):
        result = {"nonce": "n", "passed": True, "reason": "ok"}
        with patch("evals.oracle_runner.secrets.token_hex", return_value="n"):
            # The control: with nothing wrong, this file is accepted.
            self.assertEqual(self._run_with_result_file(json.dumps(result)), (True, "ok"))
            for change in ({"passed": 1}, {"passed": "true"}, {"reason": None}, {"extra": 1}):
                with self.subTest(change=change):
                    passed, reason = self._run_with_result_file(json.dumps({**result, **change}))
                    self.assertIs(passed, False)
                    self.assertIn("crashed with exit code 0", reason)

    def test_nonce_is_consumed_before_any_app_code_runs(self):
        # settings.py is the first file of the app to be imported.
        code = "import sys\nraise OSError(repr(sys.stdin.read()))\n"
        passed, reason = run_oracle("bad_lookup", [Edit("settings.py", "import os\n", code)])
        self.assertFalse(passed)
        self.assertIn("OSError: ''", reason)

    def test_app_that_deletes_the_run_directory_is_a_failed_oracle(self):
        passed, reason = self._run_with_view_code(
            "    import os, shutil, tempfile\n"
            "    shutil.rmtree(tempfile.gettempdir())\n"
            "    os._exit(0)\n"
        )
        self.assertIs(passed, False)
        self.assertEqual(reason, "crashed with exit code 0: no output")

    def test_subprocess_has_no_ambient_variables_and_no_explain_errors_middleware(self):
        ambient = {
            "OPENAI_API_KEY": "x",
            "ORACLE_TEST_token": "x",
            "ORACLE_TEST_SECRET_VALUE": "x",
            "ORACLE_TEST_PLAIN": "x",
            "DATABASE_URL": "x",
        }
        code = (
            "    import os\n"
            "    from django.conf import settings\n"
            f"    seen = sorted(set(os.environ) & {set(ambient)!r})\n"
            '    raise RuntimeError(f"env={seen} middleware={settings.MIDDLEWARE}")\n'
        )
        with patch.dict(os.environ, ambient):
            passed, reason = self._run_with_view_code(code)
        self.assertFalse(passed)
        self.assertIn("RuntimeError: env=[] middleware=[]", reason)

    def test_home_and_temp_directory_are_the_runs_own(self):
        passed, reason = self._run_with_view_code(
            "    import os, sys, tempfile\n"
            "    run_dir = os.path.dirname(sys.argv[3])\n"
            '    dirs = [os.environ["HOME"], tempfile.gettempdir()]\n'
            '    raise RuntimeError(f"own={[path == run_dir for path in dirs]}")\n'
        )
        self.assertFalse(passed)
        self.assertIn("RuntimeError: own=[True, True]", reason)

    def test_real_fixture_app_is_byte_identical_after_a_run(self):
        before = _fixture_app_files()
        passed, reason = run_oracle("import_typo", FIXES["import_typo"].known_good)
        self.assertTrue(passed, reason)
        self.assertEqual(_fixture_app_files(), before)
