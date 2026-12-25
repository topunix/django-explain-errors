"""Fetch a project's source at a pinned commit.

The source is only ever read. Nothing here, or in anything that uses the
checkout, may import it, run it or put it on sys.path.
"""
import os
import re
import subprocess
import tempfile
from pathlib import Path

# Outside fixtures/, so an index built from a checkout cannot reach a
# fixture's fix or traceback.
CHECKOUTS_DIR = Path(__file__).resolve().parent / "checkouts"

# Set on every command, over whatever the user's own git configuration says.
_GIT_CONFIG = (
    # A relative core.hooksPath in the user's configuration would otherwise run
    # hooks from the fetched tree.
    f"core.hooksPath={os.devnull}",
    # A link could lead out of the checkout. Without links, git writes a small
    # file that holds the link's target.
    "core.symlinks=false",
    "core.autocrlf=false",
    "submodule.recurse=false",
    "protocol.version=2",  # lets a client ask for any commit by its hash
)

# Set while a git hook runs, for example one that runs the tests. They would
# point these commands at the hook's repository.
_REPOSITORY_VARIABLES = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


class FetchError(Exception):
    """The source could not be fetched, or is not the commit asked for."""


def fetch_source(repo_url, sha, checkouts_dir=CHECKOUTS_DIR):
    """The path of a checkout of `repo_url` at commit `sha`, fetched on first
    use and reused afterwards. Raises FetchError. Only the first call for a
    commit needs the network.
    """
    checkouts_dir = Path(checkouts_dir)
    repo_name = re.sub(r"[^\w.-]", "_", repo_url.rstrip("/").rpartition("/")[2])
    checkout = checkouts_dir / f"{repo_name}-{sha}"
    if checkout.is_dir():
        _verify_commit(checkout, sha)
        return checkout

    checkouts_dir.mkdir(parents=True, exist_ok=True)
    # Moved into place once complete, so an interrupted fetch is never reused.
    with tempfile.TemporaryDirectory(prefix=".fetching-", dir=checkouts_dir) as tmp:
        incomplete = Path(tmp) / "checkout"
        incomplete.mkdir()
        _git(incomplete, "init", "--quiet", "--template=")
        _git(incomplete, "fetch", "--quiet", "--depth=1", "--no-tags", "--", repo_url, sha)
        _git(incomplete, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        _verify_commit(incomplete, sha)
        incomplete.rename(checkout)
    return checkout


def run_git(checkout, *args, stdin=None):
    """Run git in `checkout`. Returns the CompletedProcess, whatever its exit
    code, with bytes for output.
    """
    env = {name: value for name, value in os.environ.items() if name not in _REPOSITORY_VARIABLES}
    env["GIT_TERMINAL_PROMPT"] = "0"  # fail rather than ask for a password
    env["GIT_LFS_SKIP_SMUDGE"] = "1"
    config = [arg for setting in _GIT_CONFIG for arg in ("-c", setting)]
    return subprocess.run(
        ["git", *config, "-C", str(checkout), *args],
        env=env, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


def _git(checkout, *args):
    result = run_git(checkout, *args)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise FetchError(f"git {args[0]} failed: {message}")
    return result.stdout.decode("utf-8", errors="replace").strip()


def _verify_commit(checkout, sha):
    head = _git(checkout, "rev-parse", "HEAD")
    if head != sha:
        raise FetchError(f"{checkout} is at {head}, not {sha}. Delete it to fetch it again.")
