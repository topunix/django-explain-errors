"""Tests for the fix-validity pipeline (evals/fix_validity.py).

No network and no API calls: every patch-writer reply is scripted.
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import openai

from evals.fix_validity import (
    PATCHER_MAX_TOKENS,
    PATCHER_PROMPT_TEMPLATES,
    WEAK_ORACLES,
    build_report,
    build_source_section,
    format_report,
    get_patcher_model,
    load_sources,
    make_patch_writer,
    parse_patch_reply,
    plan_items,
    restore_record,
    verify_patches,
    write_patch,
    write_patches,
)
from evals.fixtures import FIXTURES, FIXTURES_BY_NAME
from evals.oracle_fixes import FIXES, VIEWS
from evals.oracle_runner import FIXTURE_APP_DIR, apply_edits, fixture_app_digest, run_oracle
from evals.run import _git_sha

REPO_ROOT = Path(__file__).resolve().parent.parent

NO_FIX_REPLY = '{"fix_proposed": false, "edits": []}'
EDIT = {"path": "blog/views.py", "old": "a", "new": "b"}
FIX_REPLY = json.dumps({"fix_proposed": True, "edits": [EDIT]})


def _response(content, finish_reason="stop"):
    return MagicMock(
        choices=[MagicMock(message=MagicMock(content=content), finish_reason=finish_reason)],
        usage=MagicMock(prompt_tokens=100, completion_tokens=10),
    )


def _openai_error(cls, **attributes):
    """An openai exception without the httpx request its constructor needs."""
    exc = Exception.__new__(cls)
    exc.args = ("boom",)
    vars(exc).update(attributes)
    return exc


def _call(fixture, rag_enabled, run_index=0, **fields):
    side = "rag_on" if rag_enabled else "rag_off"
    return {
        "fixture": fixture.name,
        "group": fixture.group,
        "rag_enabled": rag_enabled,
        "run_index": run_index,
        "explanation": f"sentinel-{side}-{fixture.name}",
        "traceback": f"sentinel-traceback-{fixture.name}",
        "generation_failed": False,
        **fields,
    }


def _judgment(fixture, run_index=0, rag_on_is_a=True, rag_on=(True, True), rag_off=(True, True)):
    """`rag_on` and `rag_off` are (identifies_cause, fix_would_work)."""
    on, off = (
        dict(zip(("identifies_cause", "fix_would_work"), answers)) for answers in (rag_on, rag_off)
    )
    return {
        "fixture": fixture.name,
        "group": fixture.group,
        "run_index": run_index,
        "judge_failure": False,
        "rag_on_is_a": rag_on_is_a,
        "a": on if rag_on_is_a else off,
        "b": off if rag_on_is_a else on,
    }


def _item(
    name="bad_lookup",
    arm="rag_on",
    status="proposed",
    explained=None,
    would_work=None,
    mode="adapted",
    **fields,
):
    """An item as the patch stage writes it, or as the verify stage does when
    `fields` has a verdict.
    """
    return {
        "fixture": name,
        "group": FIXTURES_BY_NAME[name].group,
        "run_index": 0,
        "arm": arm,
        "mode": mode,
        "judge_identifies_cause": explained,
        "judge_fix_would_work": would_work,
        "status": status,
        "edits": [],
        **fields,
    }


def _patches(items, **fields):
    return {
        "source_results": "r.json",
        "source_git_sha": "abc",
        "source_generation": {"failures": 0, "calls": len(items)},
        "git_sha": "def",
        "patcher_model": "m",
        "fixture_app_sha256": fixture_app_digest(),
        "items": items,
        **fields,
    }


class PatcherPromptTest(unittest.TestCase):
    """What the patch writer sees, taken from the prompts stage 1 sends."""

    @classmethod
    def setUpClass(cls):
        calls = [_call(fixture, on) for fixture in FIXTURES for on in (False, True)]
        prompts = []

        def complete(prompt):
            prompts.append(prompt)
            return _response(NO_FIX_REPLY)

        with patch("builtins.print"):
            items = write_patches({"calls": calls}, "r.json", "m", complete)["items"]
        cls.source = build_source_section()
        cls.prompts = {
            (item["fixture"], item["arm"], item["mode"]): prompt
            for item, prompt in zip(items, prompts)
        }

    def test_every_fixture_has_a_prompt_per_arm_and_mode(self):
        rows = [
            ("rag_on", "adapted"),
            ("rag_on", "literal"),
            ("rag_off", "adapted"),
            ("rag_off", "literal"),
            ("control", "adapted"),
        ]
        self.assertEqual(
            set(self.prompts), {(fixture.name, *row) for fixture in FIXTURES for row in rows}
        )

    def test_adapted_prompt_is_the_one_the_first_run_used(self):
        # The patcher_prompt_sha256 in the results of run 51684101808.
        self.assertEqual(
            hashlib.sha256(PATCHER_PROMPT_TEMPLATES["adapted"].encode("utf-8")).hexdigest(),
            "d67064d24b589a5700ca8a218ca62b660cfc8f1f3b3063551910bd978c212b2b",
        )

    def test_modes_differ_only_in_their_rules(self):
        prompts = [self.prompts["bad_lookup", "rag_on", mode] for mode in ("adapted", "literal")]
        rules = [prompt.split("## Rules\n")[1].split("## Reply format\n")[0] for prompt in prompts]
        self.assertNotIn("Use the explanation's code exactly as written.", rules[0])
        self.assertIn("Use the explanation's code exactly as written.", rules[1])
        self.assertEqual(
            prompts[0].replace(rules[0], "<rules>"), prompts[1].replace(rules[1], "<rules>")
        )

    def test_prompt_leaks_nothing_about_the_fixture(self):
        for (name, arm, mode), prompt in self.prompts.items():
            fixture = FIXTURES_BY_NAME[name]
            # Checked without the arm's own explanation, whose sentinel here
            # is built from the fixture's name.
            prompt = prompt.replace(f"sentinel-{arm}-{name}", "")
            forbidden = {
                "traceback": "sentinel-traceback",
                "another explanation": "sentinel-",
                "name": name,
                "cause": fixture.expected_cause,
                "exception": fixture.expected_exception,
            }
            for label, text in forbidden.items():
                with self.subTest(fixture=name, arm=arm, mode=mode, forbidden=label):
                    self.assertNotIn(text, prompt)
            with self.subTest(fixture=name, arm=arm, mode=mode, forbidden="fix location"):
                # Two locations are a bare file path, which is also the
                # heading of that file in every fixture's prompt.
                self.assertNotIn(fixture.expected_fix_location, prompt.replace(self.source, ""))
                if ":" in fixture.expected_fix_location:
                    self.assertNotIn(fixture.expected_fix_location, prompt)

    def test_only_the_explanation_differs_between_prompts(self):
        without_explanation = {
            (mode, prompt[: prompt.rindex("## Explanation")])
            for (_, _, mode), prompt in self.prompts.items()
        }
        self.assertEqual(len(without_explanation), len(PATCHER_PROMPT_TEMPLATES))
        for (name, arm, _), prompt in self.prompts.items():
            if arm != "control":
                self.assertTrue(prompt.endswith(f"## Explanation\n\nsentinel-{arm}-{name}\n"))

    def test_nothing_from_the_oracles_or_their_fixes(self):
        for mode in PATCHER_PROMPT_TEMPLATES:
            prompt = self.prompts["bad_lookup", "rag_on", mode]
            for fixes in FIXES.values():
                for edit in [*fixes.known_good, *fixes.alternative, *fixes.swallow]:
                    self.assertNotIn(edit.new, prompt)
            for module in ("oracles.py", "oracle_fixes.py"):
                source = (REPO_ROOT / "evals" / module).read_text(encoding="utf-8")
                for line in source.splitlines():
                    if len(line.strip()) > 25:
                        self.assertNotIn(line.strip(), prompt)

    def test_control_prompt_names_the_request_and_no_other_fixture_field(self):
        for fixture in FIXTURES:
            with self.subTest(fixture=fixture.name):
                prompt = self.prompts[fixture.name, "control", "adapted"]
                explanation = prompt.split("## Explanation\n\n")[1]
                self.assertEqual(
                    explanation, f"The request {fixture.method} {fixture.url} fails.\n"
                )

    def test_source_section_has_every_source_file_and_no_generated_one(self):
        for path in ("blog/views.py", "blog/templates/blog/post_archive.html", "settings.py"):
            self.assertIn(f"### {path}\n", self.source)
        self.assertIn("    author = Author.objects.get(name=name)\n", self.source)
        for absent in ("__pycache__", ".eval_rag_index", str(FIXTURE_APP_DIR)):
            self.assertNotIn(absent, self.source)

    def test_source_section_is_sanitized(self):
        self.assertNotIn("fixture-blog-insecure-dev-key", self.source)
        self.assertNotIn("ada@example.com", self.source)

    def test_every_known_good_edit_can_be_copied_from_the_source_section(self):
        # Redaction must not make a correct fix impossible to express.
        for name, fixes in FIXES.items():
            for edit in [*fixes.known_good, *fixes.alternative]:
                self.assertIn(edit.old, self.source, name)


class ParsePatchReplyTest(unittest.TestCase):

    def test_valid_reply_returns_its_edits(self):
        self.assertEqual(parse_patch_reply(FIX_REPLY), [EDIT])

    def test_no_fix_reply_returns_no_edits(self):
        self.assertEqual(parse_patch_reply(NO_FIX_REPLY), [])

    def test_malformed_replies_raise(self):
        for reply in (
            "not json",
            f"```json\n{FIX_REPLY}\n```",
            "[]",
            "{}",
            '{"edits": []}',
            '{"fix_proposed": false}',
            '{"fix_proposed": "yes", "edits": []}',
            '{"fix_proposed": true, "edits": {}}',
            '{"fix_proposed": true, "edits": ["x"]}',
            '{"fix_proposed": true, "edits": [{"path": "a", "old": "b"}]}',
            '{"fix_proposed": true, "edits": [{"path": "a", "old": "b", "new": null}]}',
            '{"fix_proposed": true, "edits": []}',
            json.dumps({"fix_proposed": False, "edits": [EDIT]}),
        ):
            with self.subTest(reply=reply), self.assertRaises(ValueError):
                parse_patch_reply(reply)


class WritePatchTest(unittest.TestCase):

    def _write(self, *outcomes):
        """Each call returns, or raises, the next outcome."""
        complete = MagicMock(side_effect=outcomes)
        record = write_patch(complete, "the prompt", sleep=lambda seconds: None)
        for call in complete.call_args_list:
            self.assertEqual(call.args, ("the prompt",))
        return record, complete.call_count

    def test_a_refusal_for_the_in_flight_budget_is_retried(self):
        body = {"metadata": {"limit_source": "openrouter_in_flight_budget"}}
        refusal = _openai_error(openai.APIStatusError, status_code=402, body=body)
        clean, _ = self._write(_response(FIX_REPLY))
        # More of them than there are attempts.
        record, calls = self._write(*[refusal] * 6, _response(FIX_REPLY))
        self.assertEqual(calls, 7)
        # Counted in `retries`, with no field of their own.
        self.assertEqual(record, {**clean, "retries": 6})

    def test_fix_is_recorded_with_its_reply_and_tokens(self):
        record, calls = self._write(_response(FIX_REPLY))
        self.assertEqual(calls, 1)
        self.assertEqual(
            record,
            {
                "status": "proposed",
                "edits": [EDIT],
                "error": None,
                "raw_reply": FIX_REPLY,
                "retries": 0,
                "prompt_tokens": 100,
                "completion_tokens": 10,
            },
        )

    def test_no_fix_is_not_a_failure(self):
        record, _ = self._write(_response(NO_FIX_REPLY))
        self.assertEqual(record["status"], "no_fix_proposed")
        self.assertEqual(record["edits"], [])
        self.assertIsNone(record["error"])

    def test_malformed_reply_is_patcher_failed_and_not_retried(self):
        record, calls = self._write(_response("Sure! Here is the fix."))
        self.assertEqual(calls, 1)
        self.assertEqual(record["status"], "patcher_failed")
        self.assertIn("not valid JSON", record["error"])
        self.assertEqual(record["raw_reply"], "Sure! Here is the fix.")
        self.assertEqual(record["prompt_tokens"], 100)

    def test_transient_error_and_empty_reply_are_retried(self):
        record, calls = self._write(
            _openai_error(openai.RateLimitError, status_code=429),
            _response(None),
            _response(FIX_REPLY),
        )
        self.assertEqual(calls, 3)
        self.assertEqual(record["status"], "proposed")
        self.assertEqual(record["retries"], 2)
        self.assertEqual(record["prompt_tokens"], 200)

    def test_exhausted_retries_and_permanent_errors_are_patcher_failed(self):
        record, calls = self._write(*[_openai_error(openai.APITimeoutError)] * 5)
        self.assertEqual((record["status"], record["retries"], calls), ("patcher_failed", 4, 5))

        record, calls = self._write(_openai_error(openai.AuthenticationError, status_code=401))
        self.assertEqual((record["status"], record["retries"], calls), ("patcher_failed", 0, 1))
        self.assertEqual(record["error"], "boom")

    def test_hitting_the_output_cap_names_the_patch_writers_cap(self):
        record, calls = self._write(_response(None, finish_reason="length"))
        self.assertEqual(calls, 1)
        self.assertEqual(
            record["error"],
            "patch writer hit the output cap with no content "
            f"(PATCHER_MAX_TOKENS={PATCHER_MAX_TOKENS})",
        )


class RestoreRedactedTest(unittest.TestCase):
    """Edits copied from the sanitized source, translated to the real files."""

    # As the patch writer sees the two rows that share a name.
    FIRST = '    Author.objects.create(name="Grace Hopper", email="[REDACTED]")  # id 3'
    SECOND = '    Author.objects.create(name="Grace Hopper", email="[REDACTED]")'
    REAL_FIRST = FIRST.replace("[REDACTED]", "grace1@example.com")
    REAL_SECOND = SECOND.replace("[REDACTED]", "grace2@example.com")

    def _restore(self, *edits, sources=None):
        """`edits` are (path, old, new)."""
        edits = [dict(zip(("path", "old", "new"), edit)) for edit in edits]
        record = {"status": "proposed", "edits": edits, "error": None}
        restored = restore_record(record, sources or load_sources())
        self.assertEqual(restored["reply_edits"], edits)
        return restored

    def _assert_unchanged(self, restored):
        self.assertEqual(restored["status"], "proposed")
        self.assertEqual(restored["edits"], restored["reply_edits"])

    def _assert_blocked(self, restored, reason):
        self.assertEqual(restored["status"], "blocked_by_redaction")
        self.assertEqual(restored["edits"], [])
        self.assertIn(reason, restored["reason"])

    def test_sanitizer_keeps_the_line_count_of_every_fixture_app_file(self):
        for path, (real, sanitized) in load_sources().items():
            with self.subTest(path=path):
                self.assertEqual(real.count("\n"), sanitized.count("\n"))

    def test_edits_from_the_first_run_remove_the_second_row(self):
        both = f"{self.FIRST}\n{self.SECOND}"
        seed = (FIXTURE_APP_DIR / "seed.py").read_bytes().decode("utf-8")
        for old, new in (
            (both, self.FIRST),
            (both + "\n", self.FIRST + "\n"),
            (self.SECOND + "\n", ""),
        ):
            with self.subTest(old=old), tempfile.TemporaryDirectory() as tmp:
                restored = self._restore(("seed.py", old, new))
                self.assertEqual(restored["status"], "proposed")
                edits = [tuple(edit.values()) for edit in restored["edits"]]
                patched = Path(tmp) / "seed.py"
                patched.write_bytes(seed.encode("utf-8"))
                apply_edits(tmp, edits)
                self.assertEqual(
                    patched.read_bytes().decode("utf-8"),
                    seed.replace(self.REAL_SECOND + "\n", ""),
                )
                passed, reason = run_oracle("non_unique_get", edits)
                self.assertTrue(passed, reason)

    def test_edit_covering_only_part_of_a_redacted_line_is_blocked(self):
        for old in (
            self.SECOND.strip() + "\n",  # starts in the middle of the line
            self.FIRST[:-1],  # ends in the middle of it
            f"{self.FIRST.strip()}\n{self.SECOND}\n",
        ):
            with self.subTest(old=old):
                self._assert_blocked(
                    self._restore(("seed.py", old, "")), "covers only part of redacted line"
                )

    def test_one_blocked_edit_blocks_the_whole_patch(self):
        good = ("blog/views.py", "import csvv\n", "import csv\n")
        self._assert_blocked(
            self._restore(good, ("seed.py", self.SECOND.strip() + "\n", "")), "seed.py: "
        )

    def test_different_line_count_is_blocked(self):
        sources = {"a.py": ("one\ntwo\n", "one two\n")}
        self._assert_blocked(
            self._restore(("a.py", "one", "1"), sources=sources), "changed the number of lines"
        )

    def test_edit_without_redacted_text_is_unchanged(self):
        for edit in (
            ("blog/views.py", "import csvv\n", "import csv\n"),
            ("seed.py", '        title="Second Post",\n', '        title="Third Post",\n'),
            ("seed.py", "  # id 3\n", "\n"),  # on a redacted line, but as it really reads
            ("seed.py", "\n\n    hello_world = ", "\n    hello_world = "),  # after one
        ):
            with self.subTest(edit=edit):
                self._assert_unchanged(self._restore(edit))

    def test_edit_that_does_not_match_once_is_left_for_the_verify_stage(self):
        for edit in (
            ("seed.py", self.SECOND, ""),  # also the start of the row above
            ("seed.py", "no such text [REDACTED]", ""),
            ("missing.py", self.SECOND + "\n", ""),
        ):
            with self.subTest(edit=edit):
                self._assert_unchanged(self._restore(edit))

    def test_edits_are_translated_against_the_result_of_the_ones_before(self):
        restored = self._restore(
            ("seed.py", '"""Seed data for the fixture blog."""\n', ""),  # moves every line up
            ("seed.py", f"{self.FIRST}\n", f"{self.FIRST}\n    # The next row is a duplicate.\n"),
            ("seed.py", f"duplicate.\n{self.SECOND}\n", "gone.\n"),
        )
        self.assertEqual(
            [(edit["old"], edit["new"]) for edit in restored["edits"][1:]],
            [
                (
                    f"{self.REAL_FIRST}\n",
                    f"{self.REAL_FIRST}\n    # The next row is a duplicate.\n",
                ),
                (f"duplicate.\n{self.REAL_SECOND}\n", "gone.\n"),
            ],
        )

    def test_lines_that_redaction_made_equal_keep_their_order(self):
        sources = {"a.py": ("x = 1\nx = 2\n", "x = _\nx = _\n")}
        restored = self._restore(
            ("a.py", "x = _\nx = _\n", "x = _\ny = 0\nx = _\n"), sources=sources
        )
        self.assertEqual(
            restored["edits"],
            [{"path": "a.py", "old": "x = 1\nx = 2\n", "new": "x = 1\ny = 0\nx = 2\n"}],
        )


class MakePatchWriterTest(unittest.TestCase):

    def test_uses_the_packages_client_and_token_parameter_fallback(self):
        sent = []

        def create(**kwargs):
            sent.append(kwargs)
            if "max_tokens" in kwargs:
                raise _openai_error(
                    openai.BadRequestError, param="max_tokens", code="unsupported_parameter"
                )
            return _response(FIX_REPLY)

        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}), patch(
            "openai.OpenAI"
        ) as client_class:
            client = client_class.return_value.with_options.return_value
            client.chat.completions.create.side_effect = create
            complete = make_patch_writer("patcher-model")
            complete("one")
            complete("two")

        self.assertEqual(client_class.call_args.kwargs["api_key"], "test-key")
        client_class.return_value.with_options.assert_called_once_with(max_retries=0)
        caps = [set(kwargs) & {"max_tokens", "max_completion_tokens"} for kwargs in sent]
        # The rejected parameter is tried once and then remembered.
        self.assertEqual(caps, [{"max_tokens"}] + [{"max_completion_tokens"}] * 2)
        self.assertEqual(sent[-1]["max_completion_tokens"], PATCHER_MAX_TOKENS)
        self.assertEqual(sent[-1]["model"], "patcher-model")
        self.assertEqual(sent[-1]["messages"], [{"role": "user", "content": "two"}])

    def test_model_defaults_to_the_generators(self):
        from django.test import override_settings

        with override_settings(OPENAI_MODEL="generator-model"):
            for value, expected in (("", "generator-model"), ("other", "other")):
                with patch.dict("os.environ", {"EVAL_PATCHER_MODEL": value}):
                    self.assertEqual(get_patcher_model(), expected)


class PlanItemsTest(unittest.TestCase):

    fixture = FIXTURES_BY_NAME["bad_lookup"]

    def _judge_fields(self, results):
        return {
            (item["arm"], item["run_index"]): (
                item["judge_identifies_cause"],
                item["judge_fix_would_work"],
            )
            for item in plan_items(results)
        }

    def test_one_item_per_usable_explanation_and_mode_and_one_control_per_run(self):
        calls = [_call(self.fixture, on, run) for on in (False, True) for run in (0, 1)]
        calls[0].update(explanation=None, generation_failed=True)
        self.assertEqual(
            [
                (item["arm"], item["run_index"], item["mode"])
                for item in plan_items({"calls": calls})
            ],
            [
                ("rag_off", 1, "adapted"),
                ("rag_off", 1, "literal"),
                ("rag_on", 0, "adapted"),
                ("rag_on", 0, "literal"),
                ("rag_on", 1, "adapted"),
                ("rag_on", 1, "literal"),
                ("control", 0, "adapted"),
                ("control", 1, "adapted"),
            ],
        )

    def test_judge_answers_follow_the_side_and_not_the_letter(self):
        for rag_on_is_a in (True, False):
            with self.subTest(rag_on_is_a=rag_on_is_a):
                judgment = _judgment(
                    self.fixture, 0, rag_on_is_a, rag_on=(True, False), rag_off=(False, True)
                )
                fields = self._judge_fields(
                    {
                        "calls": [_call(self.fixture, on) for on in (False, True)],
                        "judgments": [judgment],
                    }
                )
                self.assertEqual(fields["rag_on", 0], (True, False))
                self.assertEqual(fields["rag_off", 0], (False, True))
                self.assertEqual(fields["control", 0], (None, None))

    def test_judge_answers_are_unknown_without_a_scored_comparison(self):
        for judgments in (
            [{**_judgment(self.fixture), "judge_failure": True, "a": None, "b": None}],
            [{**_judgment(self.fixture), "judgment_skipped": True}],
            [{**_judgment(self.fixture), "rag_on_is_a": None}],
            [{**_judgment(self.fixture), "a": None, "b": {}}],
            [],
        ):
            with self.subTest(judgments=judgments):
                fields = self._judge_fields(
                    {"calls": [_call(self.fixture, True)], "judgments": judgments}
                )
                self.assertEqual(fields["rag_on", 0], (None, None))

    def test_old_results_files_load(self):
        self.assertEqual(plan_items({}), [])
        call = {"fixture": "bad_lookup", "rag_enabled": True, "explanation": "Use annotate()."}
        judgment = {"fixture": "bad_lookup", "rag_on_is_a": True}
        items = plan_items({"calls": [call], "judgments": [judgment]})
        self.assertEqual([item["arm"] for item in items], ["rag_on", "rag_on", "control"])
        self.assertIsNone(items[0]["judge_identifies_cause"])


class WritePatchesTest(unittest.TestCase):

    def test_records_where_the_patches_came_from(self):
        fixture = FIXTURES_BY_NAME["bad_lookup"]
        results = {"git_sha": "abc", "calls": [_call(fixture, True)]}
        with patch("builtins.print"):
            patches = write_patches(results, "r.json", "m", lambda prompt: _response(FIX_REPLY))
        items = patches.pop("items")
        self.assertEqual([item["status"] for item in items], ["proposed"] * 3)
        self.assertEqual(
            patches,
            {
                "source_results": "r.json",
                "source_git_sha": "abc",
                "source_generation": {"failures": 0, "calls": 1},
                "git_sha": _git_sha(),
                "patcher_model": "m",
                "patcher_prompt_sha256": {
                    mode: hashlib.sha256(template.encode("utf-8")).hexdigest()
                    for mode, template in PATCHER_PROMPT_TEMPLATES.items()
                },
                "fixture_app_sha256": fixture_app_digest(),
            },
        )


    def test_edits_are_stored_for_the_real_files_and_as_the_reply_had_them(self):
        edit = {"path": "seed.py", "old": RestoreRedactedTest.SECOND + "\n", "new": ""}
        partial = {**edit, "old": RestoreRedactedTest.SECOND.strip() + "\n"}
        replies = [_response(NO_FIX_REPLY)] + [
            _response(json.dumps({"fix_proposed": True, "edits": [reply]}))
            for reply in (partial, edit)
        ]
        results = {"calls": [_call(FIXTURES_BY_NAME["non_unique_get"], True)]}
        with patch("builtins.print"):
            patches = write_patches(results, "r.json", "m", lambda prompt: replies.pop())
        restored, blocked, _ = patches["items"]
        self.assertEqual(
            restored["edits"], [{**edit, "old": RestoreRedactedTest.REAL_SECOND + "\n"}]
        )
        self.assertEqual(restored["reply_edits"], [edit])
        self.assertEqual(blocked["status"], "blocked_by_redaction")
        self.assertEqual(blocked["reply_edits"], [partial])


class VerifyPatchesTest(unittest.TestCase):

    def test_scripted_patches_for_every_fixture(self):
        items = [
            _item(fixture.name, arm, edits=[edit._asdict() for edit in edits])
            for fixture in FIXTURES
            for arm, edits in (
                ("rag_on", FIXES[fixture.name].known_good),
                ("rag_off", FIXES[fixture.name].swallow),
            )
        ]
        verified = verify_patches(_patches(items))["items"]
        self.assertEqual(len(verified), 2 * len(FIXTURES))
        for item in verified:
            with self.subTest(fixture=item["fixture"], arm=item["arm"]):
                self.assertEqual(item["status"], "patch_applied")
                self.assertIs(item["verified"], item["arm"] == "rag_on", item["reason"])

    def test_no_item_stops_the_batch(self):
        crash = {
            "path": VIEWS,
            "old": "    authors = Author.objects.filter(post_count__gt=1)\n",
            "new": "    import os\n    os._exit(0)\n",
        }
        good = [edit._asdict() for edit in FIXES["bad_lookup"].known_good]
        items = [
            _item(edits=[crash]),
            _item(edits=[{"path": VIEWS, "old": "no such text", "new": "x"}]),
            _item(edits=[{"path": "blog/\0.py", "old": "a", "new": "b"}]),
            _item(edits=[{**crash, "new": "\ud800"}]),
            _item(edits=good),
        ]
        crashed, unmatched, nul_path, surrogate, fixed = verify_patches(_patches(items))["items"]
        self.assertEqual((crashed["status"], crashed["verified"]), ("patch_applied", False))
        self.assertIn("crashed with exit code 0", crashed["reason"])
        self.assertEqual(unmatched["status"], "patch_failed")
        self.assertIn("text to replace not found: 'no such text'", unmatched["reason"])
        self.assertEqual(nul_path["status"], "patch_failed")
        self.assertEqual(surrogate["status"], "patch_failed")
        for item in (unmatched, nul_path, surrogate):
            self.assertNotIn("verified", item)
        self.assertTrue(fixed["verified"], fixed["reason"])

    def test_patch_that_does_not_parse_is_recorded_and_not_verified(self):
        # The oracle's reason is no evidence: this app fails to start for
        # another reason, and says so with the word SyntaxError.
        raises = {
            "path": VIEWS,
            "old": "from django.http import HttpResponse\n",
            "new": "raise SyntaxError('no')\n",
        }
        # From the first run: one stray space in a slice.
        corrupted = {"path": VIEWS, "old": "[start:start + 5]", "new": "[start:s tart + 5]"}
        template = {
            "path": "blog/templates/blog/post_timeago.html",
            "old": "{% load humanize %}\n",
            "new": "",
        }
        items = [_item(edits=[edit]) for edit in (raises, corrupted, template)]
        raised, broken, untouched = verify_patches(_patches(items))["items"]
        self.assertIn("SyntaxError", raised["reason"])
        self.assertEqual(raised["parses"], {VIEWS: True})
        self.assertEqual(broken["parses"], {VIEWS: False})
        self.assertEqual((broken["status"], broken["verified"]), ("patch_applied", False))
        self.assertEqual(untouched["parses"], {})

    def test_error_in_the_runner_itself_is_not_verified(self):
        outcomes = [OSError("disk full"), (True, "ok")]
        with patch("evals.fix_validity.run_oracle", side_effect=outcomes):
            first, second = verify_patches(_patches([_item(), _item()]))["items"]
        by_verdict = {item["verified"]: item for item in (first, second)}
        self.assertIn("disk full", by_verdict[False]["reason"])
        self.assertEqual(by_verdict[True]["reason"], "ok")

    def test_items_without_a_patch_pass_through_untouched(self):
        items = [
            _item(status="no_fix_proposed"),
            _item(status="patcher_failed", error="boom"),
            _item(status="blocked_by_redaction", reason="seed.py: ..."),
        ]
        with patch("evals.fix_validity.run_oracle") as run_oracle:
            self.assertEqual(verify_patches(_patches(items))["items"], items)
        run_oracle.assert_not_called()

    def test_item_without_a_mode_is_adapted(self):
        old = _item(status="no_fix_proposed")
        del old["mode"]
        items = [old, _item(status="no_fix_proposed", mode="literal")]
        verified = verify_patches(_patches(items))["items"]
        self.assertEqual([item["mode"] for item in verified], ["adapted", "literal"])

    def test_old_results_file_loads_as_adapted(self):
        """What the first version of the verify stage wrote: no modes, no
        `parses`, and a report of another shape, which is built anew.
        """
        items = [
            _item(status="patch_applied", verified=True, reason="ok"),
            _item(status="patch_failed", reason="no match"),
        ]
        for item in items:
            del item["mode"]
        old = _patches(items, patcher_prompt_sha256="0" * 64, report={"arms": {"rag_on": {}}})
        with patch("evals.fix_validity.run_oracle") as run_oracle:
            results = verify_patches(old)
        run_oracle.assert_not_called()
        self.assertEqual(results["items"], [{"mode": "adapted", **item} for item in items])
        lines = format_report(results).splitlines()
        self.assertIn(
            "| rag_on adapted | all | 2 | 0 (2 unknown) | 2 | 1 | 0 (1 unknown) | 1 | 0 | 0 |",
            lines,
        )
        self.assertIn(
            "| rag_on literal | all | 0 | 0 (0 unknown) | 0 | 0 | 0 | 0 | 0 | 0 |", lines
        )

    def test_other_fixture_app_refuses_to_run(self):
        with patch("evals.fix_validity.run_oracle") as run_oracle:
            with self.assertRaisesRegex(SystemExit, "another version of evals/fixture_app/"):
                verify_patches(_patches([_item()], fixture_app_sha256="0" * 64))
        run_oracle.assert_not_called()


class ReportTest(unittest.TestCase):

    ITEMS = [
        # The comparison behind the third was a judge failure: unknown.
        _item(status="patch_applied", verified=True, explained=True, would_work=True, parses={}),
        _item(
            status="patch_applied",
            verified=False,
            explained=True,
            would_work=True,
            parses={VIEWS: False, "seed.py": True},
        ),
        _item(status="patch_applied", verified=True, parses={VIEWS: True}),
        _item(status="no_fix_proposed", explained=False, would_work=False),
        _item(status="patcher_failed", explained=True, would_work=True),
        _item(status="blocked_by_redaction", explained=True, would_work=True),
        _item("import_typo", status="patch_failed", explained=True, would_work=False),
        # The same explanation as the first item, carried out literally.
        _item(
            status="patch_applied",
            verified=False,
            explained=True,
            would_work=True,
            mode="literal",
            parses={},
        ),
        # Written before `parses` was recorded.
        _item("missing_profile", "rag_off", "patch_applied", True, False, verified=True),
        _item(arm="control", status="no_fix_proposed"),
        _item(arm="control", status="patch_applied", verified=False, parses={VIEWS: True}),
    ]

    def setUp(self):
        self.report = build_report(self.ITEMS)

    def test_counts_per_arm_mode_and_group(self):
        def row(explanations, explained, unknown, proposed, applied, verified, **others):
            return {
                "explanations": explanations,
                "explained": explained,
                "explained_unknown": unknown,
                "fix_proposed": proposed,
                "patch_applied": applied,
                "verified": verified,
                "does_not_parse": 0,
                "does_not_parse_unknown": 0,
                "patcher_failed": 0,
                "blocked_by_redaction": 0,
                **others,
            }

        excluded = {"patcher_failed": 1, "blocked_by_redaction": 1}
        self.assertEqual(
            self.report["arms"],
            {
                "rag_on adapted": {
                    "A": row(4, 2, 1, 3, 3, 2, **excluded, does_not_parse=1),
                    "B": row(1, 1, 0, 1, 0, 0),
                    "all": row(5, 3, 1, 4, 3, 2, **excluded, does_not_parse=1),
                },
                "rag_on literal": {
                    "A": row(1, 1, 0, 1, 1, 0),
                    "B": row(0, 0, 0, 0, 0, 0),
                    "all": row(1, 1, 0, 1, 1, 0),
                },
                "rag_off adapted": {
                    "A": row(1, 1, 0, 1, 1, 1, does_not_parse_unknown=1),
                    "B": row(0, 0, 0, 0, 0, 0),
                    "all": row(1, 1, 0, 1, 1, 1, does_not_parse_unknown=1),
                },
                "rag_off literal": {group: row(0, 0, 0, 0, 0, 0) for group in ("A", "B", "all")},
                "control": {
                    "A": row(2, None, None, 1, 1, 0),
                    "B": row(0, None, None, 0, 0, 0),
                    "all": row(2, None, None, 1, 1, 0),
                },
            },
        )

    def test_counts_per_fixture_mark_the_weak_oracles(self):
        fixtures = self.report["fixtures"]
        self.assertEqual(list(fixtures), ["bad_lookup", "missing_profile", "import_typo"])
        self.assertEqual(
            fixtures["bad_lookup"],
            {
                "weak_oracle": False,
                "rag_on adapted": {"verified": 2, "attempted": 4},
                "rag_on literal": {"verified": 0, "attempted": 1},
                "rag_off adapted": {"verified": 0, "attempted": 0},
                "rag_off literal": {"verified": 0, "attempted": 0},
                "control": {"verified": 0, "attempted": 2},
            },
        )
        self.assertTrue(fixtures["missing_profile"]["weak_oracle"])
        self.assertEqual(
            set(WEAK_ORACLES), {"none_attribute", "missing_profile", "missing_post_key"}
        )

    def test_judge_versus_oracle_counts_only_items_the_oracle_ran_on(self):
        def table(yes, no, explanations, no_patch=0, no_answer=0):
            return {
                "explanations": explanations,
                "judge_yes": dict(zip(("verified", "not_verified"), yes)),
                "judge_no": dict(zip(("verified", "not_verified"), no)),
                "left_out_no_applied_patch": no_patch,
                "left_out_no_judge_answer": no_answer,
            }

        self.assertEqual(
            self.report["judge_vs_oracle"],
            {
                "rag_on adapted": table((1, 1), (0, 0), 5, no_patch=2, no_answer=1),
                "rag_on literal": table((0, 1), (0, 0), 1),
                "rag_off adapted": table((0, 0), (1, 0), 1),
                "rag_off literal": table((0, 0), (0, 0), 0),
            },
        )

    def test_printed_report_carries_the_counts_and_the_caveats(self):
        text = format_report({**_patches(self.ITEMS), "report": self.report})
        for line in (
            "| rag_on adapted | A | 4 | 2 (1 unknown) | 3 | 3 | 1 | 2 | 1 | 1 |",
            "| rag_on literal | A | 1 | 1 (0 unknown) | 1 | 1 | 0 | 0 | 0 | 0 |",
            "| rag_off adapted | A | 1 | 1 (0 unknown) | 1 | 1 | 0 (1 unknown) | 1 | 0 | 0 |",
            "| control | A | 2 | n/a | 1 | 1 | 0 | 0 | 0 | 0 |",
            "| Fixture | rag_on adapted | rag_on literal | rag_off adapted | rag_off literal "
            "| control |",
            "| `bad_lookup` | 2 of 4 | 0 of 1 | 0 of 0 | 0 of 0 | 0 of 2 |",
            "| `missing_profile` (weak oracle) | 0 of 0 | 0 of 0 | 1 of 1 | 0 of 0 | 0 of 0 |",
            "#### rag_on adapted",
            "| would work | 1 | 1 |",
            "| would not | 0 | 0 |",
            "Left out: 3 of 5 explanations (2 with no applied patch, 1 with no answer from the "
            "judge).",
            "#### rag_off literal",
        ):
            self.assertIn(line, text.splitlines())
        self.assertIn("provisional: the judge is not calibrated", text)
        self.assertIn("can come from the patch writer as well as from the judge", text)
        self.assertNotIn("%", text)


class EndToEndTest(unittest.TestCase):

    def _run(self, *args, **kwargs):
        proc = subprocess.run(
            [sys.executable, *args], capture_output=True, text=True, timeout=180, **kwargs
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def test_results_file_to_report(self):
        """Both stages in processes of their own: the first with a mocked
        patch writer, the second as a user would run it, without an API key.
        """
        fixtures = [FIXTURES_BY_NAME[name] for name in ("bad_lookup", "url_name_typo")]
        results = {
            "git_sha": "abc",
            "calls": [_call(fixture, on) for on in (False, True) for fixture in fixtures],
            "judgments": [
                _judgment(fixtures[0], rag_on_is_a=False, rag_off=(True, False)),
                {"fixture": "url_name_typo", "run_index": 0, "judge_failure": True},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "results.json").write_text(json.dumps(results), encoding="utf-8")
            self._run(
                "-m", "tests._eval_fix_validity_e2e_runner",
                "patch", "--results", str(tmp / "results.json"), "--out", str(tmp / "p.json"),
                cwd=str(REPO_ROOT),
            )
            env = {name: value for name, value in os.environ.items() if "API_KEY" not in name}
            printed = self._run(
                str(REPO_ROOT / "evals" / "fix_validity.py"),
                "verify", "--patches", str(tmp / "p.json"), "--out", str(tmp / "new" / "v.json"),
                cwd=str(tmp),
                env=env,
            )
            verified = json.loads((tmp / "new" / "v.json").read_text(encoding="utf-8"))

        self.assertEqual(verified["source_results"], "results.json")
        self.assertEqual(verified["patcher_model"], "patcher-test-model")
        self.assertEqual(verified["verify_git_sha"], _git_sha())
        self.assertEqual(
            {
                (item["fixture"], item["arm"], item["mode"]): item.get("verified")
                for item in verified["items"]
            },
            {
                ("bad_lookup", "rag_on", "adapted"): True,
                ("bad_lookup", "rag_on", "literal"): True,
                ("bad_lookup", "rag_off", "adapted"): False,
                ("bad_lookup", "rag_off", "literal"): False,
                ("bad_lookup", "control", "adapted"): None,
                ("url_name_typo", "rag_on", "adapted"): True,
                ("url_name_typo", "rag_on", "literal"): True,
                ("url_name_typo", "rag_off", "adapted"): False,
                ("url_name_typo", "rag_off", "literal"): False,
                ("url_name_typo", "control", "adapted"): None,
            },
        )
        arms = verified["report"]["arms"]
        for mode in ("adapted", "literal"):
            self.assertEqual(arms[f"rag_on {mode}"]["all"]["verified"], 2)
            self.assertEqual(arms[f"rag_on {mode}"]["all"]["explained_unknown"], 1)
        self.assertEqual(arms["control"]["all"]["fix_proposed"], 0)
        # Nothing but the report, which the workflow copies to its summary.
        self.assertEqual(printed, format_report(verified) + "\n")


class WorkflowTest(unittest.TestCase):
    """The job that runs model-written code must hold no credential."""

    @classmethod
    def setUpClass(cls):
        path = REPO_ROOT / ".github" / "workflows" / "fix-validity.yml"
        cls.workflow = path.read_text(encoding="utf-8")
        cls.before_jobs, jobs = cls.workflow.split("\njobs:\n")
        cls.patch_job, cls.verify_job = jobs.split("\n  verify:\n")

    def test_verify_job_has_no_credential(self):
        self.assertIn("fix_validity.py verify", self.verify_job)
        for text in ("secrets.", "API_KEY", "secrets[", "secrets:", "github.token", "GITHUB_TOKEN"):
            with self.subTest(text=text):
                self.assertNotIn(text, self.verify_job)
                # Nor by inheriting one from the workflow.
                self.assertNotIn(text, self.before_jobs)
        self.assertEqual(self.verify_job.count("actions/checkout@"), 1)
        self.assertIn("persist-credentials: false", self.verify_job)
        self.assertIn("    permissions:\n      contents: read\n    steps:", self.verify_job)

    def test_patch_job_runs_only_the_patch_stage(self):
        self.assertIn("fix_validity.py patch", self.patch_job)
        self.assertNotIn("fix_validity.py verify", self.patch_job)
        self.assertIn("needs: patch", self.verify_job)

    def test_runs_only_by_hand_and_with_a_timeout_per_job(self):
        self.assertIn("\non:\n  workflow_dispatch:\n    inputs:\n", self.before_jobs)
        for trigger in ("push:", "pull_request", "schedule:", "workflow_run", "workflow_call"):
            self.assertNotIn(trigger, self.before_jobs)
        for job in (self.patch_job, self.verify_job):
            self.assertIn("    timeout-minutes: ", job)


if __name__ == "__main__":
    unittest.main()
