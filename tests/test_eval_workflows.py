"""Tests of the text of the workflows that run the eval harnesses. The one for
fix validity is tested in test_eval_fix_validity.py.
"""
import unittest
from pathlib import Path

WORKFLOWS_DIR = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def read_workflow(name):
    """The parts of a workflow before and after its `jobs:` line."""
    return (WORKFLOWS_DIR / name).read_text(encoding="utf-8").split("\njobs:\n")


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


if __name__ == "__main__":
    unittest.main()
