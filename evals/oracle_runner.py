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
import ast
import contextlib
import glob
import hashlib
import json
import os
import secrets
import shutil
import signal
import site
import subprocess
import sys
import tempfile
import time
from collections import namedtuple
from fnmatch import fnmatch
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
REPO_ROOT = EVALS_DIR.parent
FIXTURE_APP_DIR = EVALS_DIR / "fixture_app"

# What running the harness leaves in the fixture app: not part of its source.
GENERATED_PATTERNS = ("__pycache__", "*.sqlite3", ".eval_rag_index.db*")

TIMEOUT_SECONDS = 30
KILL_SECONDS = 5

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


def fixture_app_sources():
    """{path: content} for the fixture app's own files, without generated
    ones. Paths are relative to the app's root; contents are bytes.
    """
    sources = {}
    for path in sorted(FIXTURE_APP_DIR.rglob("*")):
        relative = path.relative_to(FIXTURE_APP_DIR)
        generated = any(
            fnmatch(part, pattern) for part in relative.parts for pattern in GENERATED_PATTERNS
        )
        if path.is_file() and not generated:
            sources[relative.as_posix()] = path.read_bytes()
    return sources


def fixture_app_digest():
    """A sha256 over the paths and contents of `fixture_app_sources`, the same
    whichever line endings git checked out.
    """
    digest = hashlib.sha256()
    for path, content in fixture_app_sources().items():
        digest.update(path.encode("utf-8") + b"\0")
        digest.update(content.replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def find_once(path, text, old):
    """Return where `old` starts in `text`, the content of the file at `path`.
    Raises EditError unless it occurs exactly once.
    """
    first = text.find(old) if old else -1
    if first == -1:
        raise EditError(f"{path}: text to replace not found: {old!r}")
    if text.find(old, first + 1) != -1:
        raise EditError(f"{path}: text to replace occurs more than once: {old!r}")
    return first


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
        first = find_once(path, text, old)
        patched = text[:first] + new + text[first + len(old):]
        target.write_bytes(patched.encode("utf-8"))


def check_syntax(edits):
    """Return {path: whether it still parses} for each .py file in `edits`,
    with all of them applied. The files are parsed, never executed. Raises
    EditError like `run_oracle`.
    """
    with tempfile.TemporaryDirectory(prefix="syntax-") as app_dir:
        app_dir = Path(app_dir) / "fixture_app"
        _copy_fixture_app(app_dir)
        apply_edits(app_dir, edits)
        return {
            path: _parses((app_dir / path).read_bytes())
            for path, _, _ in edits
            if path.endswith(".py")
        }


def _parses(source):
    try:
        ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # The last three: a null byte on older Pythons, and nesting too deep
        # for the parser.
        return False
    return True


def _copy_fixture_app(app_dir):
    shutil.copytree(
        FIXTURE_APP_DIR, app_dir, ignore=shutil.ignore_patterns(*GENERATED_PATTERNS)
    )


def run_oracle(name, edits=(), timeout=TIMEOUT_SECONDS):
    """Return the OracleResult for fixture `name` with `edits` applied.

    A patched app that crashes or outlives `timeout` is a failed oracle with
    a reason. Edits that do not apply raise EditError. Processes the patched
    app started are killed before this returns.
    """
    with tempfile.TemporaryDirectory(prefix="oracle-") as work_dir:
        work_dir = Path(work_dir)
        app_dir = work_dir / "fixture_app"
        _copy_fixture_app(app_dir)
        apply_edits(app_dir, edits)

        # The verdict comes back in a file, so output printed by the patched
        # app cannot be mistaken for it, and carries a nonce, so neither can a
        # file the app writes there. Output goes to a file rather than a pipe,
        # so a process the app leaves behind cannot block the runner.
        nonce = secrets.token_hex(16)
        result_path = work_dir / "result.json"
        output_path = work_dir / "output.txt"
        with open(output_path, "wb") as output, subprocess.Popen(
            [
                sys.executable, "-m", "evals.oracle_runner",
                name, str(app_dir), str(result_path),
            ],
            cwd=str(work_dir),
            env=_child_env(work_dir),
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # ignored on Windows
        ) as proc:
            try:
                proc.communicate(nonce.encode("ascii"), timeout)
            except subprocess.TimeoutExpired:
                return OracleResult(False, f"timed out after {timeout} seconds")
            finally:
                _kill_run(proc, work_dir)

        result = _read_result(result_path, nonce)
        if result is None:
            reason = f"crashed with exit code {proc.returncode}: {_last_line(output_path)}"
            result = OracleResult(False, reason)
        return result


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


def _kill_run(proc, work_dir):
    """Kill `proc` and every process it started, whether or not it has exited.

    Its process group covers most of them. On Linux, one that moved to a
    session of its own is found by the environment it inherited, which names
    this run's directory. On Windows only `proc` itself is killed.
    """
    if os.name == "nt":
        proc.kill()
        return
    deadline = time.monotonic() + KILL_SECONDS
    while True:
        # Nothing left to kill is fine; macOS reports it as PermissionError.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        # Looked up again after each kill, because a process can start another
        # before it dies.
        pids = _pids_started_by_run(work_dir)
        if not pids or time.monotonic() > deadline:
            return
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(0.01)


def _pids_started_by_run(work_dir):
    """The live processes whose environment names `work_dir`. Zombies do not
    count: theirs reads as empty. Always an empty list without a Linux /proc.
    """
    pids = []
    for path in glob.glob("/proc/[0-9]*/environ"):
        try:
            environ = Path(path).read_bytes()
        except OSError:
            continue  # it exited, or belongs to another user
        if os.fsencode(work_dir) in environ:
            pids.append(int(Path(path).parent.name))
    return pids


def _read_result(path, nonce):
    """Return the OracleResult in the file at `path`, or None unless the file
    is exactly what `_child_main` writes for this run's `nonce`.
    """
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(result, dict) or set(result) != {"nonce", "passed", "reason"}:
        return None
    passed, reason = result["passed"], result["reason"]
    if result["nonce"] != nonce or not isinstance(passed, bool) or not isinstance(reason, str):
        return None
    return OracleResult(passed, reason)


def _last_line(output_path):
    """The last line the subprocess printed, shortened to fit in a reason."""
    try:
        lines = output_path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        lines = []  # the patched app deleted it
    return next((line.strip()[:300] for line in reversed(lines) if line.strip()), "no output")


def _child_main(name, app_dir, result_path):
    """Runs in the subprocess. An error that escapes leaves no result file,
    which the parent reports as a crash.
    """
    # Read before any of the patched app's code runs, its settings included.
    nonce = sys.stdin.read()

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
    passed, reason = ORACLES[name](Client(raise_request_exception=False))
    result = {"nonce": nonce, "passed": passed, "reason": reason}
    Path(result_path).write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    _child_main(*sys.argv[1:])
