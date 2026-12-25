"""Tracebacks from issues: scrub one for storage, parse one, and tell whether it
names a given file. No I/O.
"""
import keyword
import os
import re
from collections import namedtuple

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

# Without ", in", it is where a SyntaxError is, not a frame. The debug page has no
# line number for a frame whose source it could not read.
_FILE_LINE = re.compile(r' *File "(.+)"(?:, line (\d+))?(?:, in (.+))?')
_REPEATED = "[Previous line repeated "
_EXCEPTION_LINE = re.compile(r"([A-Za-z_][\w.<>]*)(?::| *$)")

# Up to the directory that installed packages sit in, and a standard library file
# (on Windows, C:/Python39/Lib/json/decoder.py).
_PACKAGES_DIR = re.compile(r".*/(?:(?:site|dist)-packages|[^/]+\.egg)/")
_STDLIB_FILE = re.compile(r".*/(?:lib(?:64)?/python\d[\d.]*|[Pp]ython\d[\d.-]*/[Ll]ib)/")
_PATH_LIKE = re.compile(r"[^\s\"'`(),:;<>=\[\]]+")

# line is 0 and code is "" where the traceback does not have them. text is the
# frame's lines as recorded.
Frame = namedtuple("Frame", ["file", "line", "function", "code", "text"])

# ending is what follows the frames, as recorded: the exception.
ParsedTraceback = namedtuple("ParsedTraceback", ["frames", "ending"])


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
    it, log prefixes, and user names in home directories, and with its code lines
    indented.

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
    lines = _indent_code_lines(lines[start:])
    return replace_home_users("\n".join(_traceback_lines(lines)).rstrip() + "\n")


def _indent_code_lines(lines):
    """`lines` with the code line under each frame line indented as Python prints
    it. Some issues have lost that, but not the indentation of the frame lines.
    """
    return [
        "    " + line if _is_unindented_code(previous, line, following) else line
        for previous, line, following in zip(["", *lines], lines, [*lines[1:], ""])
    ]


def _is_unindented_code(previous, line, following):
    if not has_frame_line(previous) or has_frame_line(line) or not re.match(r"[^\s`]", line):
        return False
    # The exception directly follows a last frame without source, such as one in
    # <frozen importlib._bootstrap>. A bare "raise" is code all the same.
    exception = _EXCEPTION_LINE.match(line)
    return has_frame_line(following) or not exception or keyword.iskeyword(exception[1])


def has_frame_line(text):
    """Whether a line of `text` is the first line of a frame."""
    locations = map(_FILE_LINE.fullmatch, text.split("\n"))
    return any(location and location[3] for location in locations)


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


def parse_traceback(text):
    """The ParsedTraceback for `text`, which is a standard traceback or the debug
    page's copy-and-paste view, from its header on. Of chained exceptions, only
    the last one counts. Raises ValueError if it has no frames.

    A frame that Python printed once and marked as repeated is one Frame.
    """
    lines = text.replace("\r\n", "\n").split("\n")
    starts = [number for number, line in enumerate(lines) if _CHAINED.match(line)] or [0]
    blocks, ending = [], []
    for line in lines[starts[-1] + 1:]:
        location = None if ending else _FILE_LINE.fullmatch(line)
        if location and location[3]:
            blocks.append([line])
        elif not blocks:
            continue
        elif ending or location or (line.strip() and not line.startswith(" ")):
            ending.append(line)
        else:
            blocks[-1].append(line)
    if not blocks:
        raise ValueError("no frames")
    while not blocks[-1][-1].strip():
        ending.insert(0, blocks[-1].pop())
    return ParsedTraceback([_frame(block) for block in blocks], "\n".join(ending))


def _frame(block):
    file, line, function = _FILE_LINE.fullmatch(block[0]).groups()
    code = block[1].strip() if len(block) > 1 else ""
    if code.startswith(_REPEATED):
        code = ""
    return Frame(file, int(line or 0), function, code, "\n".join(block) + "\n")


def ends_with_exception(ending, name, message):
    """Whether `ending`, from a ParsedTraceback, has exception class `name` with
    `message`, whole. `name` may leave out the module, and `message` may be "".
    """
    # The debug page has the class without the module or an enclosing class.
    page = (
        rf"Exception Type: {re.escape(name.rpartition('.')[2])}(?: at .*)?\n"
        rf"Exception Value: ?{re.escape(message)}"
    )
    standard = rf"(?:[\w.<>]+\.)?{re.escape(name)}" + (rf": {re.escape(message)}" if message else "")
    return bool(re.search(rf"^(?:{page}|{standard})\s*$", ending, re.MULTILINE))


def names_file(text, path):
    """Whether `text` names the project file at `path`, which is relative to
    the root of the project's repository.
    """
    return any(common_parts(token.rstrip("."), path) for token in _PATH_LIKE.findall(text))


def common_parts(recorded, path):
    """How many parts at the end of `recorded`, a path from a traceback, are also
    at the end of `path`, which is relative to the root of the project's
    repository. 0 if that is too few for them to be the same file.

    The project may have been installed or deployed anywhere, so only the end
    of a path is compared. Under site-packages, everything after it has to
    match: django/forms/models.py is not the project's shop/forms/models.py.
    A standard library file never matches. Elsewhere the last two parts are
    enough.
    """
    recorded = _normalized(recorded)
    wanted = path.split("/")
    installed = _PACKAGES_DIR.match(recorded)
    if installed:
        parts = recorded[installed.end():].split("/")
        enough = len(parts)
    elif _STDLIB_FILE.match(recorded):
        return 0
    else:
        parts = recorded.split("/")
        enough = min(2, len(parts), len(wanted))
    common = len(os.path.commonprefix([parts[::-1], wanted[::-1]]))
    return common if common >= enough else 0


def is_library_file(recorded):
    """Whether `recorded`, a path from a traceback, is that of an installed
    package or the standard library, on the machine it was recorded on.
    """
    recorded = _normalized(recorded)
    return bool(_PACKAGES_DIR.match(recorded) or _STDLIB_FILE.match(recorded))


def _normalized(recorded):
    return re.sub(r"[\\/]+", "/", recorded).removeprefix("./")
