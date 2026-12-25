"""Tracebacks from issues: scrub one for storage, and tell whether it names a
given file. No I/O.
"""
import re

HEADER = "Traceback (most recent call last)"

# Stands in for the user name in every home directory of a stored traceback.
HOME_USER = "user"

# A home directory up to and including the user name. Each matches only where a
# path starts, so an app called "home" inside a project is left alone. Windows
# user names may contain spaces.
_HOME_DIRS = (
    re.compile(
        r"((?:(?<!\w)[A-Za-z]:[\\/]+|(?<![\w.-])(?:/mnt)?/[a-z]/)[Uu]sers[\\/]+)"
        r'[^\\/:*?"<>|\r\n]+(?=[\\/])'
    ),
    re.compile(r"((?<![\w.-])/(?:home|Users)/)[^\s/\"']+(?=/)"),
)

_SOURCE = r"(?:[\w.-]+ *\||\[\S+\])"  # "web_1  |", "[pod/web-0/app]"
_STAMP = (
    r"(?:<\d+>)?"
    r"(?:[A-Z][a-z]{2} +\d{1,2} \d\d:\d\d:\d\d|\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)"
    r"(?:[.,]\d+)?(?:Z| ?[+-]\d\d:?\d\d)?"
)
_STREAM = r"(?:stdout|stderr) [FP]"  # what a Kubernetes node writes
_TAG = r"(?:[^\s:]+ )?\S+:"  # "myhost gunicorn[123]:"

# Each takes one space after the prefix and no more, because the rest is the
# traceback's own indentation.
_LOG_PREFIXES = [
    rf"^ *{prefix}(?: |$)"
    for prefix in (
        _SOURCE,
        rf"(?:{_SOURCE} )?{_STAMP}",
        rf"(?:{_SOURCE} )?{_STAMP} {_STREAM}",
        rf"(?:{_SOURCE} )?{_STAMP} {_TAG}",
    )
]
_TRACEBACK_LINE = rf'(?={re.escape(HEADER)}| +File ")'

_HEADER_LINE = re.compile(re.escape(HEADER) + r":?\s*$")
# Python's own wording, and the debug page's, which adds the exception.
_CHAINED = re.compile(r"(?:During handling of the|The) above exception\b")

# Up to the directory that installed packages sit in, and a standard library file.
_PACKAGES_DIR = re.compile(r".*/(?:(?:site|dist)-packages|[^/]+\.egg)/")
_STDLIB_FILE = re.compile(r".*/lib(?:64)?/python\d[\d.]*/")
_PATH_LIKE = re.compile(r"[^\s\"'`(),:;<>=\[\]]+")


def replace_home_users(text):
    """`text` with HOME_USER as the user name in every home directory."""
    for home_dir in _HOME_DIRS:
        text = home_dir.sub(rf"\1{HOME_USER}", text)
    return text


def strip_log_prefixes(text):
    """`text` without the syslog or container log prefix on each line.

    A line of a traceback has to follow the prefix somewhere, which tells the
    forms apart: in "<time> ValueError: x" the exception is not a syslog tag.
    """
    for prefix in _LOG_PREFIXES:
        if re.search(prefix + _TRACEBACK_LINE, text, re.MULTILINE):
            return re.sub(prefix, "", text, flags=re.MULTILINE)
    return text


def scrub_traceback(text):
    """The first traceback in `text`, ready to store: without the text around
    it, log prefixes, and user names in home directories.

    Exceptions chained to it are kept. An exception message ends at the first
    blank line, so read the result: text that follows without one is kept, and
    the rest of a message with a blank line in it is not. Raises ValueError if
    there is no traceback.
    """
    lines = strip_log_prefixes(text.replace("\r\n", "\n")).split("\n")
    start = next((i for i, line in enumerate(lines) if _HEADER_LINE.search(line)), None)
    if start is None:
        raise ValueError(f"no line ends with {HEADER!r}")
    lead = lines[start].partition(HEADER)[0]
    lines[start] = lines[start][len(lead):]
    if lead.isspace():  # an indented code block
        lines = [line[len(lead):] if line.startswith(lead) else line for line in lines]
    return replace_home_users("\n".join(_traceback_lines(lines[start:])).rstrip() + "\n")


def _traceback_lines(lines):
    """Yield the leading `lines` that belong to a traceback."""
    in_frames = True
    for number, line in enumerate(lines):
        if line.startswith("```"):
            return
        if not line.strip():
            following = next((later for later in lines[number:] if later.strip()), "")
            # The debug page also has blank lines between frames, and an
            # "Exception Type:" line after them.
            goes_on = _CHAINED.match(following) or in_frames and (
                following.startswith((" ", HEADER, "Exception Type:"))
            )
            if not goes_on:
                return
        elif _CHAINED.match(line) or _HEADER_LINE.search(line):
            in_frames = True
        elif not line.startswith(" "):
            in_frames = False  # the exception itself
        yield line


def names_file(text, path):
    """Whether `text` names the project file at `path`, which is relative to
    the root of the project's repository.

    The project may have been installed or deployed anywhere, so only the end
    of a path is compared. Under site-packages, everything after it has to
    match: django/forms/models.py is not the project's shop/forms/models.py.
    A standard library file never matches. Elsewhere the last two parts are
    enough.
    """
    wanted = path.split("/")
    for token in _PATH_LIKE.findall(text):
        named = re.sub(r"[\\/]+", "/", token.rstrip(".")).removeprefix("./")
        installed = _PACKAGES_DIR.match(named)
        if installed:
            parts = named[installed.end():].split("/")
            enough = len(parts)
        elif _STDLIB_FILE.match(named):
            continue
        else:
            parts = named.split("/")
            enough = min(2, len(parts), len(wanted))
        if parts[-enough:] == wanted[-enough:]:
            return True
    return False
