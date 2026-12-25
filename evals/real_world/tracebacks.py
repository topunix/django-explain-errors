"""What a stored traceback may look like: no log prefixes, no user names, and
whether it names a given file. No I/O.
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
