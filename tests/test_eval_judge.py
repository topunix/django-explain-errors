"""Plumbing tests for the eval harness's judge (evals/judge.py).

Fully mocked, same as the rest of the eval harness's plumbing tests: no
real API calls.
"""
import json
import unittest
from unittest.mock import MagicMock, call, patch

from evals.fixtures import Fixture
from evals.judge import (
    IN_FLIGHT_MAX_RETRIES,
    RAW_REPLY_MAX_CHARS,
    SIDE_RESULT_KEYS,
    JudgeParseError,
    _explanation_states_specific_details,
    build_judge_prompt,
    compare,
    format_source_section,
    parse_judge_response,
)


def _make_fixture(**overrides):
    defaults = dict(
        name="sample",
        url="/sample/",
        group="A",
        expected_exception="ValueError",
        expected_cause="a cause",
        expected_fix_location="app/views.py:sample",
    )
    defaults.update(overrides)
    return Fixture(**defaults)


VALID_RESPONSE = json.dumps(
    {
        "a": {
            "claims": [{"claim": "the fix is in sample()", "status": "verified"}],
            "identifies_cause": True,
            "points_to_fix_location": True,
            "fix_would_work": True,
            "written_for_learner": True,
        },
        "b": {
            "claims": [{"claim": "the fix is in some_other_func()", "status": "contradicted"}],
            "identifies_cause": False,
            "points_to_fix_location": False,
            "fix_would_work": False,
            "written_for_learner": False,
        },
        "winner": "A",
        "reasoning": "A is better.",
    }
)


def _client_returning(content):
    client = MagicMock()
    client.chat.completions.create.return_value = MagicMock(
        choices=[MagicMock(message=MagicMock(content=content))]
    )
    return client


class _FixedRng:
    """Stands in for random.Random: .random() always returns a fixed value,
    so tests can force which side lands in position A.
    """

    def __init__(self, value):
        self._value = value

    def random(self):
        return self._value


class ParseJudgeResponseTest(unittest.TestCase):

    def test_valid_json_parses(self):
        parsed = parse_judge_response(VALID_RESPONSE)
        self.assertEqual(parsed["winner"], "A")
        self.assertTrue(parsed["a"]["identifies_cause"])
        self.assertFalse(parsed["b"]["identifies_cause"])

    def test_malformed_json_raises_judge_parse_error(self):
        with self.assertRaises(JudgeParseError):
            parse_judge_response("this is not json")

    def test_json_that_is_not_an_object_raises(self):
        with self.assertRaises(JudgeParseError):
            parse_judge_response("[1, 2, 3]")

    def test_missing_question_key_raises(self):
        payload = json.loads(VALID_RESPONSE)
        del payload["a"]["fix_would_work"]
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_non_boolean_question_value_raises(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["fix_would_work"] = "yes"
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_missing_claims_key_is_a_judge_failure(self):
        payload = json.loads(VALID_RESPONSE)
        del payload["b"]["claims"]
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_claims_not_a_list_raises(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = "none"
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_claim_missing_claim_text_raises(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = [{"status": "verified"}]
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_claim_with_invalid_status_raises(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = [{"claim": "x", "status": "unverified"}]
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_no_fabrication_is_derived_not_read_from_response(self):
        # A raw no_fabrication key in the response is ignored -- it's always
        # computed from the claims list.
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["no_fabrication"] = False  # contradicts a's all-verified claims
        parsed = parse_judge_response(json.dumps(payload))
        self.assertTrue(parsed["a"]["no_fabrication"])

    def test_contradicted_claim_yields_no_fabrication_false(self):
        parsed = parse_judge_response(VALID_RESPONSE)
        # b's one claim is "contradicted" in VALID_RESPONSE.
        self.assertFalse(parsed["b"]["no_fabrication"])

    def test_verified_and_absent_claims_yield_no_fabrication_true(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = [
            {"claim": "x", "status": "verified"},
            {"claim": "y", "status": "absent"},
        ]
        parsed = parse_judge_response(json.dumps(payload))
        self.assertTrue(parsed["a"]["no_fabrication"])

    def test_empty_claims_list_yields_no_fabrication_true(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = []
        parsed = parse_judge_response(json.dumps(payload))
        self.assertTrue(parsed["a"]["no_fabrication"])

    def test_invalid_winner_raises(self):
        payload = json.loads(VALID_RESPONSE)
        payload["winner"] = "C"
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))

    def test_missing_reasoning_raises(self):
        payload = json.loads(VALID_RESPONSE)
        del payload["reasoning"]
        with self.assertRaises(JudgeParseError):
            parse_judge_response(json.dumps(payload))


class FormatSourceSectionTest(unittest.TestCase):

    def test_renders_each_label_and_content(self):
        rendered = format_source_section(
            [("blog/views.py", "def f():\n    pass\n"), ("blog/models.py", "x = 1")]
        )
        self.assertIn("### blog/views.py", rendered)
        self.assertIn("def f():", rendered)
        self.assertIn("### blog/models.py", rendered)
        self.assertIn("x = 1", rendered)
        # views.py section comes first, in the order given.
        self.assertLess(rendered.index("views.py"), rendered.index("models.py"))

    def test_empty_sources_yields_placeholder_not_empty_string(self):
        rendered = format_source_section([])
        self.assertTrue(rendered)
        self.assertNotIn("###", rendered)


class BuildJudgePromptTest(unittest.TestCase):

    def test_source_section_is_included(self):
        fixture = _make_fixture()
        prompt = build_judge_prompt("tb", fixture, "### blog/views.py\nreal source here", "a", "b")
        self.assertIn("real source here", prompt)

    def test_prompt_asks_for_a_claims_list_checked_against_the_source(self):
        fixture = _make_fixture()
        prompt = build_judge_prompt("tb", fixture, "src", "a", "b")
        self.assertIn("first list its specific claims", prompt)
        self.assertIn('"verified"', prompt)
        self.assertIn('"contradicted"', prompt)
        self.assertIn('"absent"', prompt)
        self.assertNotIn("no_fabrication: Does it avoid", prompt)


class CompareRandomizationTest(unittest.TestCase):

    def test_rag_on_lands_in_position_a_roughly_half_the_time(self):
        import random

        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)
        rng = random.Random(1234)

        n = 500
        a_count = sum(
            1
            for _ in range(n)
            if compare(client, "judge-model", "tb", fixture, "src", "off", "on", rng=rng)[
                "rag_on_is_a"
            ]
        )

        fraction = a_count / n
        self.assertGreater(fraction, 0.4)
        self.assertLess(fraction, 0.6)

    def test_winner_a_maps_to_rag_on_when_rag_on_is_a(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)  # winner "A"

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertTrue(result["rag_on_is_a"])
        self.assertEqual(result["winner_side"], "rag_on")

    def test_winner_a_maps_to_rag_off_when_rag_off_is_a(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)  # winner "A"

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.9))

        self.assertFalse(result["rag_on_is_a"])
        self.assertEqual(result["winner_side"], "rag_off")

    def test_winner_b_inverts_relative_to_winner_a(self):
        payload = json.loads(VALID_RESPONSE)
        payload["winner"] = "B"
        fixture = _make_fixture()
        client = _client_returning(json.dumps(payload))

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertTrue(result["rag_on_is_a"])
        self.assertEqual(result["winner_side"], "rag_off")

    def test_tie_maps_to_tie_regardless_of_position(self):
        payload = json.loads(VALID_RESPONSE)
        payload["winner"] = "tie"
        fixture = _make_fixture()
        client = _client_returning(json.dumps(payload))

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertEqual(result["winner_side"], "tie")


class CompareJudgeFailureTest(unittest.TestCase):

    def test_malformed_response_recorded_as_judge_failure_not_dropped(self):
        client = _client_returning("not json")
        fixture = _make_fixture()

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertTrue(result["judge_failure"])
        self.assertIsNotNone(result["error"])
        self.assertIn("rag_on_is_a", result)
        self.assertIsNone(result["winner_side"])

    def test_client_exception_recorded_as_judge_failure(self):
        client = MagicMock()
        client.chat.completions.create.side_effect = RuntimeError("judge endpoint down")
        fixture = _make_fixture()

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertTrue(result["judge_failure"])
        self.assertIn("judge endpoint down", result["error"])


class CompareRawReplyTest(unittest.TestCase):

    def _compare(self, client, rag_off="off"):
        return compare(
            client, "m", "tb", _make_fixture(), "src", rag_off, "on",
            rng=_FixedRng(0.1), sleep=lambda s: None,
        )

    def test_an_unparseable_reply_is_recorded(self):
        result = self._compare(_client_returning("not json"))

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["raw_reply"], "not json")

    def test_a_reply_failing_the_empty_claims_guard_is_recorded(self):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = payload["b"]["claims"] = []
        reply = json.dumps(payload)

        result = self._compare(_client_returning(reply), rag_off="Call `post_preview`.")

        self.assertIn("empty claims list", result["error"])
        self.assertEqual(result["raw_reply"], reply)

    def test_a_long_reply_is_cut(self):
        reply = "x" * RAW_REPLY_MAX_CHARS + "cut off"

        result = self._compare(_client_returning(reply))

        self.assertEqual(RAW_REPLY_MAX_CHARS, 4000)
        self.assertEqual(result["raw_reply"], "x" * 4000)

    def test_a_reply_cut_off_at_the_output_cap_is_recorded(self):
        client = MagicMock()
        client.chat.completions.create.return_value = _reply('{"a": {', finish_reason="length")

        result = self._compare(client)

        self.assertEqual(result["raw_reply"], '{"a": {')

    def test_none_without_a_reply(self):
        import openai

        for name, outcome in (
            ("API error", {"side_effect": _openai_error(openai.AuthenticationError, 401)}),
            ("empty reply", {"return_value": _reply(None)}),
            ("output cap", {"return_value": _reply(None, finish_reason="length")}),
        ):
            with self.subTest(name):
                client = MagicMock()
                client.chat.completions.create.configure_mock(**outcome)

                result = self._compare(client)

                self.assertTrue(result["judge_failure"])
                self.assertIsNone(result["raw_reply"])

    def test_a_successful_judgment_has_no_such_field(self):
        result = self._compare(_client_returning(VALID_RESPONSE))

        self.assertFalse(result["judge_failure"])
        self.assertNotIn("raw_reply", result)


class CompareIncludesClaimsInResultTest(unittest.TestCase):
    """Regression coverage for claims not reaching the results file: assert
    the actual dict compare() returns, not just that parsing didn't raise.
    """

    def test_claims_are_present_in_both_sides_of_the_result(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertEqual(
            result["a"]["claims"], [{"claim": "the fix is in sample()", "status": "verified"}]
        )
        self.assertEqual(
            result["b"]["claims"],
            [{"claim": "the fix is in some_other_func()", "status": "contradicted"}],
        )

    def test_result_sides_have_exactly_the_expected_keys(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertEqual(set(result["a"].keys()), set(SIDE_RESULT_KEYS))
        self.assertEqual(set(result["b"].keys()), set(SIDE_RESULT_KEYS))


class ExplanationStatesSpecificDetailsTest(unittest.TestCase):

    def test_none_or_empty_is_false(self):
        self.assertFalse(_explanation_states_specific_details(None))
        self.assertFalse(_explanation_states_specific_details(""))

    def test_plain_prose_is_false(self):
        self.assertFalse(
            _explanation_states_specific_details(
                "The post could not be found, so accessing its title failed."
            )
        )

    def test_backtick_code_span_is_true(self):
        self.assertTrue(
            _explanation_states_specific_details("The fix belongs in `post_preview`.")
        )

    def test_function_call_is_true(self):
        self.assertTrue(
            _explanation_states_specific_details("Call get_object_or_404(Post, slug=slug) instead.")
        )

    def test_named_file_is_true(self):
        self.assertTrue(
            _explanation_states_specific_details("The bug is in blog/views.py near the top.")
        )


class CompareClaimsGuardTest(unittest.TestCase):

    def _response_with_empty_claims(self, winner="A"):
        payload = json.loads(VALID_RESPONSE)
        payload["a"]["claims"] = []
        payload["b"]["claims"] = []
        payload["winner"] = winner
        return json.dumps(payload)

    def test_empty_claims_with_code_specific_explanation_is_a_judge_failure(self):
        fixture = _make_fixture()
        client = _client_returning(self._response_with_empty_claims())

        result = compare(
            client, "m", "tb", fixture, "src",
            "Call `post_preview` with the right kwargs.", "on", rng=_FixedRng(0.1),
        )

        self.assertTrue(result["judge_failure"])
        self.assertIn("empty claims list", result["error"])

    def test_empty_claims_with_plain_explanation_is_not_a_failure(self):
        fixture = _make_fixture()
        client = _client_returning(self._response_with_empty_claims())

        result = compare(
            client, "m", "tb", fixture, "src",
            "The post was missing, so the page couldn't be shown.",
            "It also didn't work.",
            rng=_FixedRng(0.1),
        )

        self.assertFalse(result["judge_failure"])

    def test_non_empty_claims_with_code_specific_explanation_is_not_a_failure(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)  # both sides have claims

        result = compare(
            client, "m", "tb", fixture, "src",
            "Call `post_preview` with the right kwargs.", "on", rng=_FixedRng(0.1),
        )

        self.assertFalse(result["judge_failure"])


def _openai_error(cls, status=None, body=None, headers=None):
    """An instance of the openai exception class without constructing its
    httpx request/response (which httpx package openai imports varies by
    openai version).
    """
    exc = Exception.__new__(cls)
    exc.args = ("boom",)
    if status is not None:
        exc.status_code = status
    exc.body = body
    exc.response = MagicMock(headers=headers or {})
    return exc


def _flaky_client(errors, then=VALID_RESPONSE):
    """Raises each of `errors` in turn, then returns `then`."""
    client = MagicMock()
    ok = MagicMock(
        choices=[MagicMock(message=MagicMock(content=then))],
        usage=MagicMock(prompt_tokens=7, completion_tokens=3),
    )
    client.chat.completions.create.side_effect = list(errors) + [ok]
    return client


class CompareMaxTokensTest(unittest.TestCase):

    def test_judge_request_caps_output_tokens(self):
        from evals.judge import JUDGE_MAX_TOKENS

        client = _client_returning(VALID_RESPONSE)

        compare(client, "m", "tb", _make_fixture(), "src", "off", "on", rng=_FixedRng(0.1))

        _, kwargs = client.chat.completions.create.call_args
        self.assertEqual(kwargs["max_tokens"], JUDGE_MAX_TOKENS)


class CompareRetryTest(unittest.TestCase):

    def test_pre_drawn_position_is_used_and_rng_untouched(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)

        class ExplodingRng:
            def random(self):
                raise AssertionError("rng must not be drawn when rag_on_is_a is given")

        result = compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=ExplodingRng(), rag_on_is_a=False,
        )

        self.assertFalse(result["rag_on_is_a"])

    def test_rate_limit_is_retried_and_counted(self):
        import openai

        fixture = _make_fixture()
        errors = [_openai_error(openai.RateLimitError, 429)] * 2
        client = _flaky_client(errors)
        sleeps = []

        result = compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=_FixedRng(0.1), sleep=sleeps.append,
        )

        self.assertFalse(result["judge_failure"])
        self.assertEqual(result["retries"], 2)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(client.chat.completions.create.call_count, 3)
        self.assertEqual(result["prompt_tokens"], 7)

    def test_backoff_grows_and_is_capped(self):
        import openai

        from evals import judge

        fixture = _make_fixture()
        client = _flaky_client([_openai_error(openai.InternalServerError, 503)] * 4)
        ceilings = []

        class RecordingJitter:
            def uniform(self, low, high):
                ceilings.append(high)
                return high

        original = judge._jitter_rng
        judge._jitter_rng = RecordingJitter()
        self.addCleanup(setattr, judge, "_jitter_rng", original)

        compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=_FixedRng(0.1), max_attempts=5, sleep=lambda s: None,
        )

        self.assertEqual(ceilings, [1.0, 2.0, 4.0, 8.0])

    def test_timeout_and_connection_errors_are_retried(self):
        import openai

        fixture = _make_fixture()
        client = _flaky_client(
            [_openai_error(openai.APITimeoutError), _openai_error(openai.APIConnectionError)]
        )

        result = compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=_FixedRng(0.1), sleep=lambda s: None,
        )

        self.assertFalse(result["judge_failure"])
        self.assertEqual(result["retries"], 2)

    def test_exhausted_retries_is_a_judge_failure_with_retries_recorded(self):
        import openai

        fixture = _make_fixture()
        client = MagicMock()
        client.chat.completions.create.side_effect = _openai_error(openai.RateLimitError, 429)

        result = compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=_FixedRng(0.1), max_attempts=3, sleep=lambda s: None,
        )

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 2)
        self.assertEqual(client.chat.completions.create.call_count, 3)
        self.assertIn("boom", result["error"])
        self.assertIn("rag_on_is_a", result)

    def test_non_transient_error_is_not_retried(self):
        import openai

        fixture = _make_fixture()
        client = MagicMock()
        client.chat.completions.create.side_effect = _openai_error(
            openai.AuthenticationError, 401
        )

        result = compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=_FixedRng(0.1), sleep=lambda s: self.fail("must not sleep"),
        )

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 0)
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_malformed_response_is_not_retried(self):
        fixture = _make_fixture()
        client = _client_returning("not json")

        result = compare(
            client, "m", "tb", fixture, "src", "off", "on",
            rng=_FixedRng(0.1), sleep=lambda s: self.fail("must not sleep"),
        )

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 0)
        self.assertEqual(client.chat.completions.create.call_count, 1)

    def test_clean_call_records_zero_retries(self):
        fixture = _make_fixture()
        client = _client_returning(VALID_RESPONSE)

        result = compare(client, "m", "tb", fixture, "src", "off", "on", rng=_FixedRng(0.1))

        self.assertEqual(result["retries"], 0)
        self.assertEqual(result["in_flight_retries"], 0)


def _payment_required(limit_source="openrouter_in_flight_budget", retry_after=None):
    """The 402 as the openai SDK raises it: `body` is the payload's error object."""
    import openai

    return _openai_error(
        openai.APIStatusError,
        402,
        body={"code": 402, "message": "boom", "metadata": {"limit_source": limit_source}},
        headers={} if retry_after is None else {"Retry-After": retry_after},
    )


class _MaxJitter:
    """Stands in for the jitter rng: always the most it could be asked for."""

    def uniform(self, low, high):
        return high


class CompareInFlightBudgetTest(unittest.TestCase):
    """HTTP 402 because of the requests already in flight, and any other 402."""

    def setUp(self):
        self.sleeps = []
        patcher = patch("evals.judge._jitter_rng", _MaxJitter())
        patcher.start()
        self.addCleanup(patcher.stop)

    def _compare(self, *outcomes, **kwargs):
        self.client = _scripted_client(*outcomes)
        kwargs.setdefault("rag_on_is_a", True)
        return compare(
            self.client, "m", "tb", _make_fixture(), "src", "off", "on",
            sleep=self.sleeps.append, **kwargs,
        )

    def test_retried_after_the_wait_the_header_asks_for(self):
        result = self._compare(_payment_required(retry_after="7"), _reply(VALID_RESPONSE))

        self.assertFalse(result["judge_failure"])
        self.assertEqual(self.sleeps, [7 + 1])
        self.assertEqual((result["retries"], result["in_flight_retries"]), (1, 1))

    def test_the_wait_is_clamped(self):
        self._compare(
            *(_payment_required(retry_after=value) for value in ("0", "-5", "60", "3600")),
            _reply(VALID_RESPONSE),
        )

        self.assertEqual(self.sleeps, [1 + 1, 1 + 1, 60 + 1, 60 + 1])

    def test_a_missing_or_unusable_header_falls_back_to_the_backoff(self):
        date = "Wed, 21 Oct 2026 07:28:00 GMT"
        self._compare(
            *(_payment_required(retry_after=value) for value in (None, date, "", None, None, None)),
            _reply(VALID_RESPONSE),
        )

        self.assertEqual(self.sleeps, [1, 2, 4, 8, 16, 30])

    def test_the_whole_payload_as_the_body(self):
        error = _payment_required(retry_after="7")
        error.body = {"error": error.body}

        result = self._compare(error, _reply(VALID_RESPONSE))

        self.assertFalse(result["judge_failure"])
        self.assertEqual(result["in_flight_retries"], 1)

    def test_the_error_the_sdk_makes(self):
        """The real client, so that a change to where it puts the body shows."""
        import openai

        try:
            import httpx2 as httpx
        except ImportError:
            import httpx

        payload = {
            "error": {
                "code": 402,
                "message": "in flight",
                "metadata": {"limit_source": "openrouter_in_flight_budget"},
            }
        }
        response = httpx.Response(
            402, json=payload, headers={"retry-after": "3"},
            request=httpx.Request("POST", "https://judge.invalid/chat/completions"),
        )
        error = openai.OpenAI(api_key="test-key")._make_status_error_from_response(response)

        result = self._compare(error, _reply(VALID_RESPONSE))

        self.assertFalse(result["judge_failure"])
        self.assertEqual(self.sleeps, [3 + 1])

    def test_any_other_402_is_final(self):
        import openai

        bodies = {
            "no body": None,
            "not JSON": "<html>Payment Required</html>",
            "a list": ["openrouter_in_flight_budget"],
            "no metadata": {"code": 402, "message": "boom"},
            "null metadata": {"metadata": None},
            "null error": {"error": None},
            "no limit_source": {"metadata": {"reason": "in_flight_budget_exhausted"}},
            "credits": {"metadata": {"limit_source": "openrouter_credits"}},
            "key limit": {"error": {"metadata": {"limit_source": "openrouter_key_limit"}}},
        }
        for name, body in bodies.items():
            with self.subTest(name):
                error = _openai_error(
                    openai.APIStatusError, 402, body=body, headers={"Retry-After": "1"}
                )
                result = self._compare(error, _reply(VALID_RESPONSE))

                self.assertTrue(result["judge_failure"])
                self.assertEqual(result["error"], "boom")
                self.assertEqual((result["retries"], result["in_flight_retries"]), (0, 0))
                self.assertEqual(self.sleeps, [])

    def test_the_limit_source_means_nothing_on_another_status(self):
        import openai

        error = _payment_required()
        denied = _openai_error(openai.PermissionDeniedError, 403, body=error.body)

        self.assertTrue(self._compare(denied, _reply(VALID_RESPONSE))["judge_failure"])
        self.assertEqual(self.sleeps, [])

    def test_exhaustion_is_a_judge_failure_that_names_the_budget(self):
        refusals = [_payment_required(retry_after="1")] * (IN_FLIGHT_MAX_RETRIES + 1)

        result = self._compare(*refusals, _reply(VALID_RESPONSE))

        self.assertTrue(result["judge_failure"])
        self.assertIn("in-flight budget after 20 retries", result["error"])
        self.assertIn("boom", result["error"])
        self.assertEqual((result["retries"], result["in_flight_retries"]), (20, 20))
        self.assertEqual(self.client.chat.completions.create.call_count, 21)
        self.assertIs(result["rag_on_is_a"], True)

    def test_they_do_not_use_up_the_attempts(self):
        import openai

        refusal, limited = _payment_required(retry_after="5"), _openai_error(openai.RateLimitError, 429)

        result = self._compare(
            *[refusal] * 4, limited, refusal, _reply(None), _reply(VALID_RESPONSE), max_attempts=3
        )

        self.assertFalse(result["judge_failure"])
        self.assertEqual((result["retries"], result["in_flight_retries"]), (7, 5))
        # The backoff of the two faults starts from its own beginning.
        self.assertEqual(self.sleeps, [6, 6, 6, 6, 1, 6, 2])

    def test_both_counts_survive_a_final_error(self):
        import openai

        limited = _openai_error(openai.RateLimitError, 429)

        result = self._compare(_payment_required(), limited, limited, max_attempts=2)

        self.assertTrue(result["judge_failure"])
        self.assertEqual((result["retries"], result["in_flight_retries"]), (2, 1))

    def test_both_counts_survive_a_malformed_reply(self):
        result = self._compare(_payment_required(), _reply("not json"))

        self.assertTrue(result["judge_failure"])
        self.assertEqual((result["retries"], result["in_flight_retries"]), (1, 1))

    def test_the_position_rng_is_untouched(self):
        rng = MagicMock()
        rng.random.return_value = 0.1

        self._compare(
            *[_payment_required(retry_after="1")] * 3, _reply(VALID_RESPONSE),
            rng=rng, rag_on_is_a=None,
        )

        self.assertEqual(rng.method_calls, [call.random()])


def _reply(content, prompt_tokens=7, completion_tokens=3, finish_reason="stop"):
    return MagicMock(
        choices=[MagicMock(message=MagicMock(content=content), finish_reason=finish_reason)],
        usage=MagicMock(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens),
    )


def _scripted_client(*outcomes):
    """Each call returns, or raises, the next outcome."""
    client = MagicMock()
    client.chat.completions.create.side_effect = list(outcomes)
    return client


class CompareEmptyReplyTest(unittest.TestCase):

    def _compare(self, client, **kwargs):
        kwargs.setdefault("rng", _FixedRng(0.1))
        kwargs.setdefault("sleep", lambda s: None)
        return compare(client, "m", "tb", _make_fixture(), "src", "off", "on", **kwargs)

    def test_none_content_is_retried_with_backoff(self):
        client = _scripted_client(_reply(None), _reply(VALID_RESPONSE))
        sleeps = []

        result = self._compare(client, sleep=sleeps.append)

        self.assertFalse(result["judge_failure"])
        self.assertEqual(result["retries"], 1)
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(client.chat.completions.create.call_count, 2)

    def test_whitespace_only_content_is_retried(self):
        client = _scripted_client(_reply("  \n\t "), _reply(VALID_RESPONSE))

        result = self._compare(client)

        self.assertFalse(result["judge_failure"])
        self.assertEqual(result["retries"], 1)

    def test_retry_sends_the_same_request(self):
        client = _scripted_client(_reply(None), _reply(VALID_RESPONSE))

        self._compare(client)

        first, second = client.chat.completions.create.call_args_list
        self.assertEqual(first, second)

    def test_empty_on_every_attempt_is_a_judge_failure(self):
        client = _scripted_client(*[_reply(None, finish_reason="stop")] * 3)

        result = self._compare(client, max_attempts=3)

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 2)
        self.assertEqual(client.chat.completions.create.call_count, 3)
        self.assertEqual(
            result["error"],
            "judge returned no content after 3 attempts (last finish_reason: stop)",
        )

    def test_error_omits_a_missing_finish_reason(self):
        client = _scripted_client(*[_reply(None, finish_reason=None)] * 2)

        result = self._compare(client, max_attempts=2)

        self.assertEqual(result["error"], "judge returned no content after 2 attempts")

    def test_empty_reply_at_the_output_cap_is_not_retried(self):
        from evals.judge import JUDGE_MAX_TOKENS

        client = _scripted_client(_reply(None, finish_reason="length"), _reply(VALID_RESPONSE))

        result = self._compare(client, sleep=lambda s: self.fail("must not sleep"))

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 0)
        self.assertEqual(client.chat.completions.create.call_count, 1)
        self.assertEqual(
            result["error"],
            f"judge hit the output cap with no content (JUDGE_MAX_TOKENS={JUDGE_MAX_TOKENS})",
        )

    def test_output_cap_after_an_empty_reply_stops_the_retries(self):
        client = _scripted_client(
            _reply(None, 100, 20),
            _reply("  ", 101, 30, finish_reason="length"),
            _reply(VALID_RESPONSE),
        )

        result = self._compare(client)

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 1)
        self.assertEqual(client.chat.completions.create.call_count, 2)
        self.assertEqual(result["prompt_tokens"], 201)
        self.assertEqual(result["completion_tokens"], 50)

    def test_malformed_reply_after_an_empty_one_is_not_retried(self):
        client = _scripted_client(_reply(None), _reply("not json"), _reply(VALID_RESPONSE))

        result = self._compare(client)

        self.assertTrue(result["judge_failure"])
        self.assertIn("not valid JSON", result["error"])
        self.assertEqual(result["retries"], 1)
        self.assertEqual(client.chat.completions.create.call_count, 2)

    def test_rate_limit_and_empty_reply_share_the_attempt_budget(self):
        import openai

        client = _scripted_client(
            _openai_error(openai.RateLimitError, 429), _reply(None), _reply(VALID_RESPONSE)
        )

        result = self._compare(client, max_attempts=3)

        self.assertFalse(result["judge_failure"])
        self.assertEqual(result["retries"], 2)
        self.assertEqual(client.chat.completions.create.call_count, 3)

    def test_mixed_retries_never_exceed_max_attempts(self):
        import openai

        client = _scripted_client(
            _openai_error(openai.RateLimitError, 429), _reply(None), _reply(VALID_RESPONSE)
        )

        result = self._compare(client, max_attempts=2)

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 1)
        self.assertEqual(client.chat.completions.create.call_count, 2)

    def test_tokens_are_summed_across_attempts_on_success(self):
        client = _scripted_client(
            _reply(None, 100, 20), _reply(VALID_RESPONSE, 101, 30)
        )

        result = self._compare(client)

        self.assertEqual(result["prompt_tokens"], 201)
        self.assertEqual(result["completion_tokens"], 50)

    def test_tokens_are_summed_across_attempts_on_exhaustion(self):
        client = _scripted_client(_reply(None, 100, 20), _reply(None, 101, 30))

        result = self._compare(client, max_attempts=2)

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["prompt_tokens"], 201)
        self.assertEqual(result["completion_tokens"], 50)

    def test_tokens_from_an_empty_reply_survive_a_later_api_error(self):
        import openai

        client = _scripted_client(
            _reply(None, 100, 20), _openai_error(openai.AuthenticationError, 401)
        )

        result = self._compare(client)

        self.assertTrue(result["judge_failure"])
        self.assertEqual(result["retries"], 1)
        self.assertEqual(result["prompt_tokens"], 100)
        self.assertEqual(result["completion_tokens"], 20)

    def test_position_rng_is_drawn_once_despite_empty_replies(self):
        client = _scripted_client(_reply(None), _reply(None), _reply(VALID_RESPONSE))
        rng = MagicMock()
        rng.random.return_value = 0.1

        result = self._compare(client, rng=rng)

        self.assertEqual(rng.method_calls, [call.random()])
        self.assertTrue(result["rag_on_is_a"])
