"""Tests for the fix-validity pipeline (evals/fix_validity.py).

No network and no API calls: every patch-writer reply is scripted.
"""
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import openai

from evals.fix_validity import (
    PATCHER_MAX_TOKENS,
    PATCHER_PROMPT_TEMPLATE,
    build_source_section,
    get_patcher_model,
    make_patch_writer,
    parse_patch_reply,
    plan_items,
    write_patch,
    write_patches,
)
from evals.fixtures import FIXTURES, FIXTURES_BY_NAME
from evals.oracle_fixes import FIXES
from evals.oracle_runner import FIXTURE_APP_DIR, fixture_app_digest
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
            (item["fixture"], item["arm"]): prompt for item, prompt in zip(items, prompts)
        }

    def test_every_fixture_has_a_prompt_per_arm(self):
        self.assertEqual(len(self.prompts), 3 * len(FIXTURES))

    def test_prompt_leaks_nothing_about_the_fixture(self):
        for (name, arm), prompt in self.prompts.items():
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
                with self.subTest(fixture=name, arm=arm, forbidden=label):
                    self.assertNotIn(text, prompt)
            with self.subTest(fixture=name, arm=arm, forbidden="fix location"):
                # Two locations are a bare file path, which is also the
                # heading of that file in every fixture's prompt.
                self.assertNotIn(fixture.expected_fix_location, prompt.replace(self.source, ""))
                if ":" in fixture.expected_fix_location:
                    self.assertNotIn(fixture.expected_fix_location, prompt)

    def test_only_the_explanation_differs_between_prompts(self):
        without_explanation = {
            prompt[: prompt.rindex("## Explanation")] for prompt in self.prompts.values()
        }
        self.assertEqual(len(without_explanation), 1)
        for (name, arm), prompt in self.prompts.items():
            if arm != "control":
                self.assertTrue(prompt.endswith(f"## Explanation\n\nsentinel-{arm}-{name}\n"))

    def test_nothing_from_the_oracles_or_their_fixes(self):
        prompt = self.prompts["bad_lookup", "rag_on"]
        for fixes in FIXES.values():
            for edit in fixes.known_good + fixes.swallow:
                self.assertNotIn(edit.new, prompt)
        for module in ("oracles.py", "oracle_fixes.py"):
            for line in (REPO_ROOT / "evals" / module).read_text(encoding="utf-8").splitlines():
                if len(line.strip()) > 25:
                    self.assertNotIn(line.strip(), prompt)

    def test_control_prompt_names_the_request_and_no_other_fixture_field(self):
        for fixture in FIXTURES:
            with self.subTest(fixture=fixture.name):
                explanation = self.prompts[fixture.name, "control"].split("## Explanation\n\n")[1]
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
            for edit in fixes.known_good:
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
        self.assertEqual(caps, [{"max_tokens"}, {"max_completion_tokens"}, {"max_completion_tokens"}])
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

    def test_one_item_per_usable_explanation_and_one_control_per_run(self):
        calls = [_call(self.fixture, on, run) for on in (False, True) for run in (0, 1)]
        calls[0].update(explanation=None, generation_failed=True)
        self.assertEqual(
            [(item["arm"], item["run_index"]) for item in plan_items({"calls": calls})],
            [("rag_off", 1), ("rag_on", 0), ("rag_on", 1), ("control", 0), ("control", 1)],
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
        self.assertEqual([item["arm"] for item in items], ["rag_on", "control"])
        self.assertIsNone(items[0]["judge_identifies_cause"])


class WritePatchesTest(unittest.TestCase):

    def test_records_where_the_patches_came_from(self):
        fixture = FIXTURES_BY_NAME["bad_lookup"]
        results = {"git_sha": "abc", "calls": [_call(fixture, True)]}
        with patch("builtins.print"):
            patches = write_patches(results, "r.json", "m", lambda prompt: _response(FIX_REPLY))
        items = patches.pop("items")
        self.assertEqual([item["status"] for item in items], ["proposed"] * 2)
        self.assertEqual(
            patches,
            {
                "source_results": "r.json",
                "source_git_sha": "abc",
                "source_generation": {"failures": 0, "calls": 1},
                "git_sha": _git_sha(),
                "patcher_model": "m",
                "patcher_prompt_sha256": hashlib.sha256(
                    PATCHER_PROMPT_TEMPLATE.encode("utf-8")
                ).hexdigest(),
                "fixture_app_sha256": fixture_app_digest(),
            },
        )


if __name__ == "__main__":
    unittest.main()
