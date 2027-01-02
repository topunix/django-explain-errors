"""Tests for the report of where the expected fix locations landed in retrieval
(evals/real_world/fix_locations.py).

No network and no model: the checkout and the results file are made up.
"""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evals.real_world import fix_locations
from evals.real_world.judging import fix_location_spans
from tests.test_eval_real_world import FIX_DIFF, FIXTURE, TRACEBACK, VIEWS

REPO_ROOT = Path(__file__).resolve().parent.parent

MODELS = """\
LIMIT = 3


class Order:
    status = "open"

    def total(self):
        return sum(self.lines)

    def title(self):
        return self.name
"""

TEMPLATE = "<p>\n{{ order.title }}\n</p>\n"

VIEW = "src/shop/views.py:latest_order"
METHOD = "src/shop/models.py:Order.total"
PAGE = "src/shop/order.html"


def candidate(path, start, end, rank=1, survived_cut=True, returned=True):
    return {
        "file_path": path, "start_line": start, "end_line": end, "rank": rank,
        "survived_cut": survived_cut, "returned": returned,
    }


def call(*candidates, fixture="acme_no_orders", rag_enabled=True, top_k=3):
    record = {"fixture": fixture, "rag_enabled": rag_enabled, "run_index": 0}
    if rag_enabled:
        record["retrieval"] = {"top_k": top_k, "candidates": list(candidates)}
    return record


def context(*spans):
    """The "context" of a call whose prompt carried the chunks at `spans`."""
    return [
        {"path": path, "start_line": start, "end_line": end, "text": "x"}
        for path, start, end in spans
    ]


class CountingTestCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.checkout = self.tmp / f"shop-{FIXTURE['pre_fix_sha']}"
        for name, text in (
            ("views.py", VIEWS), ("models.py", MODELS), ("order.html", TEMPLATE)
        ):
            path = self.checkout / "src/shop" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def path(self, name):
        return str(self.checkout / "src/shop" / name)

    def spans_of(self, location):
        return [
            (str(self.checkout / path), start, end)
            for path, start, end in fix_location_spans(location, self.checkout)
        ]

    def spans(self, *locations):
        return {"acme_no_orders": {location: self.spans_of(location) for location in locations}}


class LandingStateTest(CountingTestCase):

    def test_each_state_at_chunk_level(self):
        spans = self.spans_of(VIEW)
        views = self.path("views.py")
        for expected, record in (
            ("retrieved", call(candidate(views, 1, 3))),
            ("dropped by dedup", call(candidate(views, 1, 3, rank=2, returned=False))),
            ("ranking miss",
             call(candidate(views, 1, 3, rank=9, survived_cut=False, returned=False))),
            ("recall miss", call(candidate(self.path("models.py"), 1, 3))),
            ("recall miss", call()),
            ("no record", {**call(), "retrieval": None}),
        ):
            with self.subTest(expected):
                self.assertEqual(fix_locations.landing_state(record, spans), expected)

    def test_a_pin_comes_before_what_was_retrieved(self):
        spans = self.spans_of(VIEW)
        views, models = self.path("views.py"), self.path("models.py")
        for expected, pinned, record in (
            ("pinned", [[views, 3, 9]], call(candidate(views, 1, 3))),
            ("pinned", [[models, 1, 3], [views, 1, 1]], call()),
            # The pins are kept when retrieval fails.
            ("pinned", [[views, 1, 3]], {**call(), "retrieval": None}),
            ("no record", [[models, 1, 3]], {**call(), "retrieval": None}),
            ("retrieved", [[views, 4, 9]], call(candidate(views, 1, 3))),
            ("recall miss", [], call()),
        ):
            with self.subTest(expected, pinned=pinned):
                record = {**record, "pinned": pinned, "context": context(*pinned)}
                self.assertEqual(fix_locations.landing_state(record, spans), expected)

    def test_a_pin_counts_only_if_the_prompt_carried_it(self):
        spans = self.spans_of(VIEW)
        views, models = self.path("views.py"), self.path("models.py")
        pins = [[models, 1, 3], [views, 1, 3]]
        retrieved = call(candidate(views, 1, 3))
        for expected, carried, record in (
            ("pinned", pins, retrieved),
            ("retrieved", pins[:1], retrieved),
            ("recall miss", pins[:1], call()),
            ("no record", [], {**call(), "retrieval": None}),
            # A retrieved chunk that is no pin does not make the location pinned.
            ("retrieved", [pins[0], [views, 2, 3]], retrieved),
        ):
            with self.subTest(expected, carried=carried):
                record = {**record, "pinned": pins, "context": context(*carried)}
                self.assertEqual(fix_locations.landing_state(record, spans), expected)

    def test_an_arm_that_does_not_retrieve(self):
        spans = self.spans_of(VIEW)
        views, models = self.path("views.py"), self.path("models.py")
        pins = [[models, 1, 3], [views, 3, 9]]
        for expected, pinned, carried in (
            ("pinned", pins, pins),
            ("not pinned", pins, pins[:1]),  # no room for the other one
            ("not pinned", [[views, 4, 9]], [[views, 4, 9]]),
            ("not pinned", [], []),
        ):
            for arm in ("b1", "b2"):
                with self.subTest(expected, arm=arm, carried=carried):
                    record = {
                        **call(), "arm": arm, "retrieval": None,
                        "pinned": pinned, "context": context(*carried),
                    }
                    self.assertEqual(fix_locations.landing_state(record, spans), expected)

    def test_the_best_of_the_matching_candidates_counts(self):
        views = self.path("views.py")
        record = call(
            candidate(views, 1, 1, rank=1, returned=False),
            candidate(views, 2, 3, rank=8, survived_cut=False, returned=False),
        )
        self.assertEqual(
            fix_locations.landing_state(record, self.spans_of(VIEW)), "dropped by dedup"
        )

    def test_one_shared_line_is_enough(self):
        views = self.path("views.py")
        for start, end, expected in ((3, 9, "retrieved"), (4, 9, "recall miss")):
            with self.subTest(start=start):
                record = call(candidate(views, start, end))
                self.assertEqual(
                    fix_locations.landing_state(record, self.spans_of(VIEW)), expected
                )

    def test_file_level_differs_from_chunk_level(self):
        spans = self.spans(METHOD)
        # The constant at the top of the file, and not the method.
        calls = [call(candidate(self.path("models.py"), 1, 1))]
        self.assertEqual(fix_locations.tally_calls(calls, spans), {"recall miss": 1})
        self.assertEqual(
            fix_locations.tally_calls(calls, fix_locations.whole_files(spans)), {"retrieved": 1}
        )

    def test_a_method_in_the_chunk_of_its_class(self):
        self.assertEqual(self.spans_of(METHOD), [(self.path("models.py"), 7, 8)])
        record = call(candidate(self.path("models.py"), 4, 11))
        self.assertEqual(
            fix_locations.landing_state(record, self.spans_of(METHOD)), "retrieved"
        )

    def test_a_bare_path_is_the_whole_file(self):
        self.assertEqual(self.spans_of(PAGE), [(self.path("order.html"), 1, 3)])
        record = call(candidate(self.path("order.html"), 3, 3))
        self.assertEqual(fix_locations.landing_state(record, self.spans_of(PAGE)), "retrieved")


class TallyTest(CountingTestCase):

    def calls(self):
        views, models = self.path("views.py"), self.path("models.py")
        return [
            # The view is returned, the method only ranked.
            call(
                candidate(views, 1, 3, rank=2),
                candidate(models, 4, 11, rank=7, survived_cut=False, returned=False),
            ),
            call(candidate(models, 4, 11, rank=5, survived_cut=False, returned=False)),
        ]

    def test_a_call_takes_the_better_state_of_two_locations(self):
        spans = self.spans(METHOD, VIEW)
        self.assertEqual(
            fix_locations.tally_calls(self.calls(), spans), {"retrieved": 1, "ranking miss": 1}
        )
        self.assertEqual(
            fix_locations.tally_pairs(self.calls(), spans),
            {"retrieved": 1, "ranking miss": 2, "recall miss": 1},
        )

    def test_a_call_of_an_arm_that_does_not_retrieve(self):
        pin = [self.path("views.py"), 1, 3]
        calls = [
            {**call(), "arm": "b1", "retrieval": None, "pinned": pinned,
             "context": context(*pinned)}
            for pinned in ([pin], [])
        ]
        spans = self.spans(METHOD, VIEW)
        # One of its two locations is pinned in the first call, which is the better state.
        self.assertEqual(
            fix_locations.tally_calls(calls, spans), {"pinned": 1, "not pinned": 1}
        )
        self.assertEqual(
            fix_locations.tally_pairs(calls, spans), {"pinned": 1, "not pinned": 3}
        )

    def test_by_location(self):
        self.assertEqual(
            fix_locations.tally_locations(self.calls(), self.spans(METHOD, VIEW)),
            {
                ("acme_no_orders", METHOD):
                    {"calls": 2, "states": {"ranking miss": 2}, "best_rank": 5},
                ("acme_no_orders", VIEW):
                    {"calls": 2, "states": {"retrieved": 1, "recall miss": 1}, "best_rank": 2},
            },
        )

    def test_rag_off_calls_are_ignored(self):
        spans = self.spans(VIEW)
        calls = [call(rag_enabled=False), call(candidate(self.path("views.py"), 1, 3))]
        self.assertEqual(fix_locations.tally_calls(calls, spans), {"retrieved": 1})
        self.assertEqual(fix_locations.tally_pairs(calls, spans), {"retrieved": 1})
        [row] = fix_locations.tally_locations(calls, spans).values()
        self.assertEqual(row["calls"], 1)
        self.assertEqual(fix_locations.recorded_sizes(calls), ([3], [1]))


class CommandTest(CountingTestCase):

    def setUp(self):
        super().setUp()
        self.fixtures_dir = self.tmp / "fixtures"
        directory = self.fixtures_dir / FIXTURE["name"]
        directory.mkdir(parents=True)
        values = {**FIXTURE, "expected_fix_locations": [VIEW, METHOD]}
        (directory / "fixture.json").write_text(json.dumps(values), encoding="utf-8")
        (directory / "traceback.txt").write_text(TRACEBACK, encoding="utf-8")
        (directory / "fix.diff").write_text(FIX_DIFF, encoding="utf-8")
        self.results_path = self.tmp / "real-world.json"
        self.save()

    def save(self, **changes):
        # Recorded on another machine.
        root = f"/elsewhere/{self.checkout.name}/src/shop"
        results = {
            "fixture_set": "real_world",
            "fixtures": {FIXTURE["name"]: {"commit": FIXTURE["pre_fix_sha"]}},
            "calls": [
                call(rag_enabled=False),
                call(
                    candidate(f"{root}/views.py", 1, 3, rank=4, survived_cut=False,
                              returned=False),
                    candidate(f"{root}/models.py", 1, 1, rank=1),
                ),
                call(candidate("/no/such/checkout/views.py", 1, 3)),
            ],
            **changes,
        }
        self.results_path.write_text(json.dumps(results), encoding="utf-8")

    def run_main(self):
        output = io.StringIO()
        with patch.object(fix_locations, "fetch_source", return_value=self.checkout) as fetch, \
                contextlib.redirect_stdout(output):
            fix_locations.main(
                [str(self.results_path)], fixtures_dir=self.fixtures_dir,
                checkouts_dir=self.tmp / "checkouts",
            )
        fetch.assert_called_once_with(
            FIXTURE["repo_url"], FIXTURE["pre_fix_sha"], self.tmp / "checkouts"
        )
        return output.getvalue().splitlines()

    def test_the_report(self):
        lines = self.run_main()
        self.assertEqual(
            lines[0],
            "top_k: 3. Candidates recorded per call: 2. "
            '"recall miss" means "not among those recorded candidates".',
        )
        for line in (
            "| retrieved | 0 | 0 | 1 | 1 |",
            "| dropped by dedup | 0 | 0 | 0 | 0 |",
            "| ranking miss | 1 | 1 | 0 | 1 |",
            "| recall miss | 0 | 1 | 0 | 0 |",
            "| no record | 1 | 2 | 1 | 2 |",
            f"| acme_no_orders | {VIEW} | fix_in_traceback | 2 | 0 | 0 | 1 | 0 | 1 | 4 |",
            f"| acme_no_orders | {METHOD} | fix_in_traceback | 2 | 0 | 0 | 0 | 1 | 1 |  |",
        ):
            self.assertIn(line, lines)

    def test_the_report_of_a_file_without_arms_is_what_it_was(self):
        """Compared with what was printed before there were arms."""
        path = REPO_ROOT / "tests" / "data" / "eval_real_world_fix_locations.md"
        self.assertEqual(self.run_main(), path.read_text(encoding="utf-8").splitlines())

    def test_the_report_by_arm(self):
        root = f"/elsewhere/{self.checkout.name}/src/shop"
        retrieved = call(
            candidate(f"{root}/models.py", 7, 8, rank=2), candidate(f"{root}/a.py", 1, 1)
        )
        pins = [["src/shop/views.py", 1, 3], ["src/shop/models.py", 1, 1]]
        self.save(calls=[
            {**call(rag_enabled=False), "arm": "off"},
            {**retrieved, "arm": "c2", "pinned": pins, "context": context(*pins)},
            {**retrieved, "arm": "c2", "pinned": [], "context": [], "retrieval": None},
            {**retrieved, "arm": "a"},
        ])
        lines = self.run_main()
        # In the order of the run, and none for the arm without RAG.
        self.assertEqual(
            [line for line in lines if line.startswith("# ")], ["# Arm c2", "# Arm a"]
        )
        start = lines.index("# Arm a")
        pinned, plain = lines[:start], lines[start:]
        for line in (
            "| pinned | 1 | 1 | 1 | 2 |",
            "| retrieved | 0 | 1 | 0 | 0 |",
            "| no record | 1 | 2 | 1 | 2 |",
            f"| acme_no_orders | {VIEW} | fix_in_traceback | 2 | 1 | 0 | 0 | 0 | 0 | 1 |  |",
            f"| acme_no_orders | {METHOD} | fix_in_traceback | 2 | 0 | 1 | 0 | 0 | 0 | 1 | 2 |",
        ):
            self.assertIn(line, pinned)
        # Without pins, the report is that of a file without arms.
        self.save(calls=[retrieved])
        self.assertEqual(plain[2:], self.run_main())

    def calls_of_the_retrieving_arms(self):
        """Calls of off, a, c1 and c2 that have every one of the STATES."""
        root = f"/elsewhere/{self.checkout.name}/src/shop"
        views, models = f"{root}/views.py", f"{root}/models.py"
        pin = ["src/shop/views.py", 1, 3]
        pins = [pin, ["src/shop/models.py", 7, 8]]
        retrieved = call(candidate(views, 1, 3, rank=2), candidate(models, 1, 1))
        dropped = call(candidate(views, 1, 3), candidate(models, 4, 11, rank=3, returned=False))
        ranked = call(candidate(models, 4, 11, rank=9, survived_cut=False, returned=False), top_k=4)
        failed = {**call(), "retrieval": None}
        return [
            {**call(rag_enabled=False), "arm": "off"},
            *({**record, "arm": "a"} for record in (retrieved, dropped, ranked, failed)),
            *(
                {**record, "arm": "c1", "pinned": [pin], "context": context(pin)}
                for record in (retrieved, failed)
            ),
            {**dropped, "arm": "c2", "pinned": pins, "context": context(*pins)},
            {**ranked, "arm": "c2", "pinned": pins, "context": context(pin)},
        ]

    def test_the_report_of_the_retrieving_arms_is_what_it_was(self):
        """Compared with what was printed before there were arms that only pin."""
        path = REPO_ROOT / "tests" / "data" / "eval_real_world_fix_locations_by_arm.md"
        self.save(calls=self.calls_of_the_retrieving_arms())
        self.assertEqual(self.run_main(), path.read_text(encoding="utf-8").splitlines())

    def test_the_report_of_an_arm_that_does_not_retrieve(self):
        retrieving = self.calls_of_the_retrieving_arms()
        self.save(calls=retrieving)
        report_without_it = self.run_main()
        # The third one pins another part of the file that Order.total is in.
        view, method, constant = (
            ["src/shop/views.py", 1, 3], ["src/shop/models.py", 7, 8], ["src/shop/models.py", 1, 1]
        )
        self.save(calls=[
            *retrieving,
            *(
                {**call(), "arm": "b2", "retrieval": None, "pinned": [view, method, constant],
                 "context": context(*carried)}
                for carried in ([view, method], [view, constant], [])
            ),
        ])
        lines = self.run_main()
        start = lines.index("# Arm b2")
        # It changes nothing in the reports of the others.
        self.assertEqual(lines[:start], [*report_without_it, ""])
        self.assertEqual(lines[start:], [
            "# Arm b2",
            "",
            'This arm retrieves nothing. "not pinned" means that no pin in the prompt overlaps '
            "the location.",
            "",
            "## Totals",
            "",
            "A pair is one RAG-on call and one expected fix location.",
            "",
            "| State | Calls, chunk level | Pairs, chunk level | Calls, file level "
            "| Pairs, file level |",
            "| --- | --- | --- | --- | --- |",
            "| pinned | 2 | 3 | 2 | 4 |",
            "| not pinned | 1 | 3 | 1 | 2 |",
            "",
            "## By location, chunk level",
            "",
            "| Fixture | Location | Group | RAG-on calls | pinned | not pinned |",
            "| --- | --- | --- | --- | --- | --- |",
            f"| acme_no_orders | {VIEW} | fix_in_traceback | 3 | 2 | 1 |",
            f"| acme_no_orders | {METHOD} | fix_in_traceback | 3 | 1 | 2 |",
        ])

    def test_the_report_of_a_pin_that_did_not_fit(self):
        pins = [["src/shop/models.py", 1, 1], ["src/shop/views.py", 1, 3]]
        self.save(calls=[
            {**call(), "arm": "c2", "pinned": pins, "context": context(*pins[:carried])}
            for carried in (2, 1)
        ])
        lines = self.run_main()
        self.assertIn("| pinned | 1 | 1 | 2 | 3 |", lines)
        self.assertIn("| recall miss | 1 | 3 | 0 | 1 |", lines)

    def assert_exits(self, message):
        with self.assertRaises(SystemExit) as raised:
            self.run_main()
        # A message and not a number: Python prints it and exits with status 1.
        self.assertIn(message, raised.exception.code)
        self.assertNotIn("\n", raised.exception.code)

    def test_a_fixture_that_is_no_longer_stored(self):
        self.save(fixtures={"gone": {"commit": FIXTURE["pre_fix_sha"]}})
        self.assert_exits("gone: there is no such fixture any more")

    def test_a_fix_location_that_is_not_in_the_source(self):
        missing = ["src/shop/views.py:gone", "src/shop/models.py:Order.gone"]
        values = {**FIXTURE, "expected_fix_locations": missing}
        path = self.fixtures_dir / FIXTURE["name"] / "fixture.json"
        path.write_text(json.dumps(values), encoding="utf-8")
        self.assert_exits(f"{FIXTURE['name']}: not in its source: {', '.join(missing)}")

    def test_a_file_that_is_not_of_the_real_world_set(self):
        self.save(fixture_set="synthetic")
        result = subprocess.run(
            [sys.executable, "evals/real_world/fix_locations.py", str(self.results_path)],
            cwd=REPO_ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(
            result.stderr,
            f"{self.results_path} is not a results file of the real-world fixtures\n",
        )
        self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
