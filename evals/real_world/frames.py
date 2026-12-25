"""Which files of the checkout a recorded traceback's frames are in, and whether
the lines it quotes are still there.
"""
import os
from collections import namedtuple
from pathlib import Path

from evals.real_world.tracebacks import common_parts, parse_traceback

# frame is a tracebacks.Frame. path is its file in the checkout, or None if the
# frame is not in the project or its file is ambiguous. candidates are the files
# it could be, if ambiguous.
MappedFrame = namedtuple("MappedFrame", ["frame", "path", "candidates"])

# The line a traceback quotes, and what the checkout has at that place.
LineCheck = namedtuple("LineCheck", ["path", "line", "recorded", "source"])


def project_files(fixture, checkout):
    """Every file under the fixture's source_paths. Paths are relative to
    `checkout`, with forward slashes.
    """
    files = set()
    for source_path in fixture.source_paths:
        for root, directories, names in os.walk(checkout / source_path):
            if ".git" in directories:
                directories.remove(".git")
            files.update((Path(root) / name).relative_to(checkout).as_posix() for name in names)
    return sorted(files)


def map_frames(fixture, checkout):
    """A MappedFrame for each frame of the fixture's traceback, in order."""
    paths = project_files(fixture, checkout)
    return [_map_frame(frame, paths) for frame in parse_traceback(fixture.traceback).frames]


def _map_frame(frame, paths):
    common = {path: common_parts(frame.file, path) for path in paths}
    longest = max(common.values(), default=0)
    best = [path for path in paths if common[path] == longest] if longest else []
    if len(best) == 1:
        return MappedFrame(frame, best[0], [])
    return MappedFrame(frame, None, best)


def check_lines(mapped, checkout):
    """A LineCheck for each mapped frame that has a line of code recorded. They
    differ if the traceback comes from another version than the checkout.
    """
    return [
        LineCheck(path, frame.line, frame.code, _source_line(checkout / path, frame.line))
        for frame, path, _ in mapped
        if path and frame.code
    ]


def innermost_frame(mapped):
    """The last MappedFrame in the project, or None. The package's retrieval query
    is the code around its line.
    """
    return next((one for one in reversed(mapped) if one.path), None)


def innermost_check(mapped, checks):
    """The LineCheck of the innermost_frame(), or None if it has none."""
    innermost = innermost_frame(mapped)
    return checks[-1] if innermost and innermost.frame.code else None


def drifted_lines(checks):
    """The LineChecks where the checkout has something else."""
    return [check for check in checks if check.recorded != check.source]


def _source_line(path, number):
    """The line, stripped, or "" if the file is shorter."""
    lines = path.read_text(encoding="utf-8", errors="ignore").split("\n")
    return lines[number - 1].strip() if number <= len(lines) else ""


def describe_frames(mapped, checks):
    """Yield the lines to print about map_frames() and check_lines(). Drift of the
    innermost_frame() is not among them: the audit has a finding for it.
    """
    for frame, _, candidates in mapped:
        if candidates:
            yield f"AMBIGUOUS {frame.file}:{frame.line}: could be {', '.join(candidates)}"
    innermost = innermost_frame(mapped)
    if innermost is None:
        yield "UNCHECKED no frame is in the project, so retrieval has only the exception to go by"
    elif not innermost.frame.code:
        yield (
            f"UNCHECKED {innermost.path}:{innermost.frame.line}: the innermost project frame "
            "has no line of code in the traceback"
        )
    drifted = drifted_lines(checks)
    reported_by_audit = innermost_check(mapped, checks)
    for check in drifted:
        if check != reported_by_audit:
            yield (
                f"DRIFT {check.path}:{check.line}: "
                f"the traceback has {check.recorded!r}, the source {check.source!r}"
            )
    in_project = sum(path is not None for _, path, _ in mapped)
    yield (
        f"{in_project} of {len(mapped)} frames are in the project; "
        f"{len(checks) - len(drifted)} of {len(checks)} recorded lines match its source"
    )
