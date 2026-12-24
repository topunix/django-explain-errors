"""Run one fixture's oracle against a patched copy of the fixture app.

    run_oracle("bad_lookup", FIXES["bad_lookup"].known_good)

copies evals/fixture_app/ to a temporary directory, applies the edits to the
copy, and runs the oracle in a subprocess with a fresh database. The real
evals/fixture_app/ is only ever read.

A subprocess, because Django populates its app registry once per process and
every patched copy needs its own. No API is called: the explain_errors
middleware is removed and the subprocess inherits only the environment
variables in ENV_ALLOWLIST.
"""
import json
import os
import shutil
import site
import subprocess
import sys
import tempfile
from collections import namedtuple
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
FIXTURE_APP_DIR = EVALS_DIR / "fixture_app"

TIMEOUT_SECONDS = 30

# The only variables the subprocess inherits, each only if it is set. Nothing
# else in the parent's environment reaches the patched app.
ENV_ALLOWLIST = (
    "PATH",
    "LD_LIBRARY_PATH",  # a shared-library Python build may not start without it
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",  # Windows
)

OracleResult = namedtuple("OracleResult", ["passed", "reason"])


class EditError(ValueError):
    """An edit cannot be applied as written."""


def apply_edits(app_dir, edits):
    """Apply exact-string edits, in order, to the files under `app_dir`.
    Raises EditError unless each edit's old text occurs exactly once.
    """
    app_dir = Path(app_dir).resolve()
    for path, old, new in edits:
        target = (app_dir / path).resolve()
        if app_dir not in target.parents:
            raise EditError(f"{path}: outside the fixture app")
        if not target.is_file():
            raise EditError(f"{path}: no such file")
        # Bytes, so line endings survive the round trip.
        text = target.read_bytes().decode("utf-8")
        first = text.find(old) if old else -1
        if first == -1:
            raise EditError(f"{path}: text to replace not found: {old!r}")
        if text.find(old, first + 1) != -1:
            raise EditError(f"{path}: text to replace occurs more than once: {old!r}")
        patched = text[:first] + new + text[first + len(old):]
        target.write_bytes(patched.encode("utf-8"))


def run_oracle(name, edits=(), timeout=TIMEOUT_SECONDS):
    """Return the OracleResult for fixture `name` with `edits` applied.

    A patched app that crashes or outlives `timeout` is a failed oracle with
    a reason. Edits that do not apply raise EditError.
    """
    with tempfile.TemporaryDirectory(prefix="oracle-") as work_dir:
        work_dir = Path(work_dir)
        app_dir = work_dir / "fixture_app"
        shutil.copytree(
            FIXTURE_APP_DIR,
            app_dir,
            ignore=shutil.ignore_patterns("__pycache__", "*.sqlite3", ".eval_rag_index.db*"),
        )
        apply_edits(app_dir, edits)

        # The verdict comes back in a file, so output printed by the patched
        # app cannot be mistaken for it. Output goes to a file rather than a
        # pipe, so a process the app leaves behind cannot block the runner.
        result_path = work_dir / "result.json"
        output_path = work_dir / "output.txt"
        with open(output_path, "wb") as output:
            try:
                proc = subprocess.run(
                    [
                        sys.executable, "-m", "evals.oracle_runner",
                        name, str(app_dir), str(result_path),
                    ],
                    cwd=str(work_dir),
                    env=_child_env(work_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired:
                return OracleResult(False, f"timed out after {timeout} seconds")

        try:
            passed, reason = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            lines = output_path.read_text(encoding="utf-8", errors="replace").split("\n")
            last_line = next((line for line in reversed(lines) if line.strip()), "no output")
            return OracleResult(
                False, f"crashed with exit code {proc.returncode}: {last_line.strip()[:300]}"
            )
        return OracleResult(passed, reason)


def _child_env(work_dir):
    env = {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ}
    for name in ("HOME", "TMPDIR", "TEMP", "TMP"):
        env[name] = str(work_dir)
    # HOME also locates the user site directory, which is where Django is
    # after a `pip install --user`.
    env["PYTHONUSERBASE"] = site.getuserbase()
    # The subprocess starts in the temporary directory, not the repo root, so
    # that nothing resolved from the working directory (such as a .env file)
    # comes from the repo.
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["DJANGO_SETTINGS_MODULE"] = "settings"
    return env


def _child_main(name, app_dir, result_path):
    """Runs in the subprocess. An error that escapes leaves no result file,
    which the parent reports as a crash.
    """
    sys.path.insert(0, app_dir)

    from django.conf import settings

    settings.MIDDLEWARE = [
        path for path in settings.MIDDLEWARE if not path.endswith(".ExplainErrorsMiddleware")
    ]

    import django

    django.setup()

    from django.core.management import call_command
    from django.test import Client

    call_command("migrate", run_syncdb=True, verbosity=0)

    from seed import seed

    seed()

    from evals.oracles import ORACLES

    # Without this the client re-raises a view's exception instead of
    # returning the 500 the oracle is meant to judge.
    result = ORACLES[name](Client(raise_request_exception=False))
    Path(result_path).write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    _child_main(*sys.argv[1:])
