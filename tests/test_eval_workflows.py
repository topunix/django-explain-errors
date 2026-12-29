"""Tests of the workflows that run the eval harnesses: of their text, and of what
their longer scripts do. The one for fix validity is tested in
test_eval_fix_validity.py.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

requires_bash = unittest.skipUnless(shutil.which("bash"), "bash not found")


def read_workflow(name):
    """The parts of a workflow before and after its `jobs:` line."""
    return (WORKFLOWS_DIR / name).read_text(encoding="utf-8").split("\njobs:\n")


def step(name, step_name):
    """The text of one step of a workflow."""
    _, _, rest = read_workflow(name)[1].partition(f"      - name: {step_name}\n")
    return rest.partition("\n      - ")[0]


def step_script(name, step_name):
    """The script that a step runs."""
    return textwrap.dedent(step(name, step_name).partition("        run: |\n")[2])


class JudgeConcurrencyInputTest(unittest.TestCase):

    def test_both_workflows_have_it(self):
        for name in ("evals.yml", "real-world-evals.yml"):
            with self.subTest(name):
                before_jobs, jobs = read_workflow(name)
                _, _, declared = before_jobs.partition("\n      judge_concurrency:\n")
                description, input_type, default = declared.split("\n")[:3]
                self.assertIn("--judge-concurrency", description)
                self.assertEqual(input_type.strip(), "type: string")
                self.assertEqual(default.strip(), 'default: ""')

                self.assertIn("JUDGE_CONCURRENCY: ${{ inputs.judge_concurrency }}\n", jobs)
                # Checked like `runs`, and passed only when it is set.
                _, _, passed = jobs.partition('if [ -n "$JUDGE_CONCURRENCY" ]; then\n')
                check, _, rest = passed.partition("exit 1\n")
                self.assertIn(
                    '[[ "$JUDGE_CONCURRENCY" =~ ^[0-9]+$ ]] || [ "$JUDGE_CONCURRENCY" -lt 1 ]',
                    check,
                )
                self.assertIn("::error::judge_concurrency must be a positive integer", check)
                self.assertIn('args+=(--judge-concurrency "$JUDGE_CONCURRENCY")', rest)
                self.assertEqual(jobs.count("--judge-concurrency"), 1)


class StepTestCase(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.summary = self.tmp / "summary.md"

    def run_bash(self, script, *options, **variables):
        """Run it as GitHub does, in a directory of its own. Returns the
        CompletedProcess.
        """
        env = {
            **os.environ,
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "GITHUB_OUTPUT": str(self.tmp / "output"),
            "RUNNER_TEMP": str(self.tmp),
            "PYTHONPATH": str(REPO_ROOT),
            **variables,
        }
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", *options, "-c", script],
            cwd=self.tmp, env=env, timeout=60,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )


@requires_bash
class RealWorldStepTest(StepTestCase):
    """The step that runs the real-world harness, with a stand-in for python."""

    BANNER = "JUDGE FAILURES: 20 of 42 comparisons have no verdict. This run is incomplete."
    INPUTS = {
        "RUNS": "3", "ARMS": "", "FIXTURE": "", "SEED": "", "JUDGE_CONCURRENCY": "",
        "OPENAI_API_KEY": "", "EVAL_JUDGE_API_KEY": "",
        "REJUDGE_RUN_ID": "", "REJUDGE_ALL": "false",
    }

    def run_step(self, *output, status=0, **inputs):
        """Run it with a harness that prints these lines and exits with `status`.
        Its arguments are written to `self.arguments`.
        """
        self.arguments = self.tmp / "arguments"
        printed = self.tmp / "printed"
        printed.write_text("".join(f"{line}\n" for line in output), encoding="utf-8")
        python = self.tmp / "bin" / "python"
        python.parent.mkdir(exist_ok=True)
        python.write_text(
            f'#!/bin/sh\necho "$*" > "{self.arguments}"\ncat "{printed}"\nexit {status}\n',
            encoding="utf-8",
        )
        python.chmod(0o755)
        self.assertIn("        shell: bash", step("real-world-evals.yml", "Run real-world harness"))
        return self.run_bash(
            step_script("real-world-evals.yml", "Run real-world harness"), "-o", "pipefail",
            PATH=f"{python.parent}{os.pathsep}{os.environ['PATH']}", **{**self.INPUTS, **inputs},
        )

    def test_a_run_without_failures(self):
        result = self.run_step("Real-world fixtures.", "generator: g")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.summary.read_text(), "```\nReal-world fixtures.\ngenerator: g\n```\n")
        self.assertNotIn("::error::", result.stdout)
        self.assertEqual(self.arguments.read_text(), "evals/real_world/run.py --runs 3\n")

    def test_judge_failures(self):
        output = ("Real-world fixtures.", self.BANNER, "", "generator: g")
        result = self.run_step(*output, status=1)
        self.assertEqual(result.returncode, 1)
        fenced = "\n".join(("```", *output, "```\n"))
        self.assertEqual(self.summary.read_text(), f"**{self.BANNER}**\n\n{fenced}")
        self.assertIn(f"::error::{self.BANNER}\n", result.stdout)
        # In the log too.
        self.assertIn("generator: g\n", result.stdout)

    def test_any_other_failure_still_closes_the_fence(self):
        result = self.run_step("half a run", status=3)
        self.assertEqual(result.returncode, 3)
        self.assertEqual(self.summary.read_text(), "```\nhalf a run\n```\n")
        self.assertIn("::error::The harness exited with status 3.", result.stdout)

    def test_judge_concurrency(self):
        self.run_step(JUDGE_CONCURRENCY="2")
        self.assertTrue(self.arguments.read_text().endswith(" --judge-concurrency 2\n"))
        self.arguments.unlink()
        for value in ("0", "-1", "two", "2; true"):
            with self.subTest(value):
                result = self.run_step(JUDGE_CONCURRENCY=value)
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::judge_concurrency must be a positive integer", result.stdout)
                self.assertFalse(self.arguments.exists())

    def test_arms(self):
        before_jobs, jobs = read_workflow("real-world-evals.yml")
        _, _, declared = before_jobs.partition("\n      arms:\n")
        self.assertEqual(
            [line.strip() for line in declared.split("\n")[1:3]], ["type: string", 'default: ""']
        )
        self.assertIn("ARMS: ${{ inputs.arms }}\n", jobs)
        self.run_step(ARMS="a,c1,c2")
        self.assertEqual(
            self.arguments.read_text(), "evals/real_world/run.py --runs 3 --arms a,c1,c2\n"
        )
        self.arguments.unlink()
        for value in ("a, c1", "a,", ",a", "a;true", "--no-judge"):
            with self.subTest(value):
                result = self.run_step(ARMS=value)
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::arms must be a comma-separated list", result.stdout)
                self.assertFalse(self.arguments.exists())

    def test_rejudge(self):
        source = self.tmp / "rejudge-source"
        source.mkdir()
        (source / "saved.json").touch()
        # The inputs of a new run are ignored, even one that is not valid.
        inputs = {"REJUDGE_RUN_ID": "123", "RUNS": "x", "ARMS": "a c", "FIXTURE": "f", "SEED": "7"}
        for rejudge_all, option in (("false", ""), ("true", " --rejudge-all")):
            with self.subTest(rejudge_all):
                result = self.run_step(**inputs, REJUDGE_ALL=rejudge_all)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(
                    self.arguments.read_text(),
                    "evals/real_world/run.py --rejudge rejudge-source/saved.json"
                    f"{option} --seed 7\n",
                )
        self.arguments.unlink()
        for change in ((source / "another.json").touch, lambda: shutil.rmtree(source)):
            change()
            result = self.run_step(**inputs)
            self.assertEqual(result.returncode, 1)
            self.assertIn("::error::expected one results file in the artifact", result.stdout)
            self.assertFalse(self.arguments.exists())

    def test_the_rejudge_inputs_are_checked_first(self):
        script = step_script("real-world-evals.yml", "Check the rejudge inputs")
        for run_id, rejudge_all, error in (
            ("", "false", None),
            ("123", "false", None),
            ("123", "true", None),
            ("12x", "false", "rejudge_run_id must be digits only"),
            ("", "true", "rejudge_all needs a rejudge_run_id"),
        ):
            with self.subTest(run_id=run_id, rejudge_all=rejudge_all):
                result = self.run_bash(script, REJUDGE_RUN_ID=run_id, REJUDGE_ALL=rejudge_all)
                self.assertEqual(result.returncode, 1 if error else 0)
                self.assertIn(error or "", result.stdout)

    def test_the_results_are_uploaded_whatever_the_status(self):
        self.assertTrue(
            step("real-world-evals.yml", "Upload results").startswith("        if: always()\n")
        )


class RejudgeInputsTest(unittest.TestCase):

    def test_the_other_runs_results_are_downloaded(self):
        before_jobs, jobs = read_workflow("real-world-evals.yml")
        self.assertIn("\n  actions: read", before_jobs)
        _, _, declared = before_jobs.partition("\n      rejudge_run_id:\n")
        self.assertIn("runs, fixture and generator_model are ignored", declared.split("\n")[0])
        self.assertIn("\n      rejudge_all:\n", declared)
        self.assertIn("        type: boolean\n        default: false\n", declared)

        download = step("real-world-evals.yml", "Download the results to judge again")
        for line in (
            "if: inputs.rejudge_run_id != ''",
            "uses: actions/download-artifact@v8",
            "name: real-world-eval-results",
            "run-id: ${{ inputs.rejudge_run_id }}",
            "github-token: ${{ github.token }}",
            "path: rejudge-source ",
        ):
            self.assertIn(line, download)
        # The same artifact as this workflow uploads.
        self.assertIn(
            "name: real-world-eval-results\n", step("real-world-evals.yml", "Upload results")
        )


@requires_bash
class EvalsSummaryStepTest(StepTestCase):

    RESULTS = REPO_ROOT / "tests" / "data" / "eval_synthetic_results.json"

    def write_summary(self, results):
        directory = self.tmp / "evals" / "results"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "20260102T030405Z.json").write_text(json.dumps(results), encoding="utf-8")
        script = step_script("evals.yml", "Write summary").replace("python -", f'"{sys.executable}" -')
        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.summary.read_text(encoding="utf-8")

    def test_judge_failures_come_first(self):
        results = json.loads(self.RESULTS.read_text(encoding="utf-8"))
        self.assertTrue(self.write_summary(results).startswith(
            "**JUDGE FAILURES: 1 of 5 comparisons have no verdict. This run is incomplete.**\n\n"
            "## Eval results\n"
        ))

    def test_without_judge_failures(self):
        results = json.loads(self.RESULTS.read_text(encoding="utf-8"))
        results["judgments"] = [j for j in results["judgments"] if not j["judge_failure"]]
        self.assertTrue(self.write_summary(results).startswith("## Eval results\n"))

    def test_it_is_written_whatever_the_status(self):
        self.assertIn("        if: always()\n", step("evals.yml", "Write summary"))
        self.assertIn("        if: always()\n", step("evals.yml", "Upload results"))


if __name__ == "__main__":
    unittest.main()
