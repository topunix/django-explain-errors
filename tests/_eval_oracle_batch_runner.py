"""Subprocess helper for test_eval_oracles.OracleValidityTest.

Runs all 46 oracle checks (every fixture unpatched, with its known-good fix
and with its swallow fix, and one with its alternative fix) and prints one
JSON object:
{fixture name: {variant: [passed, reason]}}.

Each oracle already gets a process of its own from evals/oracle_runner.py,
because the test suite process has populated Django's app registry from
test_settings and cannot load the fixture app's `blog` app. Running the batch
from here as well keeps the suite's process, environment and mocks out of it,
and exercises the runner the way a script would.
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

from evals.fixtures import FIXTURES
from evals.oracle_fixes import FIXES
from evals.oracle_runner import run_oracle


def main():
    jobs = []
    for fixture in FIXTURES:
        fixes = FIXES[fixture.name]
        jobs.append((fixture.name, "unpatched", []))
        jobs.append((fixture.name, "known_good", fixes.known_good))
        jobs.append((fixture.name, "swallow", fixes.swallow))
        if fixes.alternative:
            jobs.append((fixture.name, "alternative", fixes.alternative))

    with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as pool:
        results = list(pool.map(lambda job: run_oracle(job[0], job[2]), jobs))

    report = {}
    for (name, variant, _), result in zip(jobs, results):
        report.setdefault(name, {})[variant] = result
    print(json.dumps(report))


if __name__ == "__main__":
    sys.exit(main())
