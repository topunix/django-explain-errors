"""The source around the project frames of a recorded traceback, as chunks to put in
the prompt ahead of what was retrieved.

How the source of a frame is chosen is in "Real-world fixtures" in
evals/METHODOLOGY.md. The checkout is read, never imported or run.
"""
import ast

from evals.real_world.frames import innermost_frame
from evals.real_world.judging import FRAME_CONTEXT_LINES, _lines, _node_lines, _source


def innermost_pins(mapped, checkout):
    """The pin of the innermost project frame, in a list. Empty if it has none."""
    innermost = innermost_frame(mapped)
    return _pins([innermost] if innermost else [], checkout)


def every_frame_pins(mapped, checkout):
    """The pins of all project frames, from the innermost outward, each once."""
    return _pins([one for one in reversed(mapped) if one.path], checkout)


def _pins(frames, checkout):
    """The source of each distinct span of `frames`, as the package's retriever
    returns a chunk, and redacted.
    """
    spans = dict.fromkeys(frame_span(one, checkout) for one in frames)
    return [
        {
            "file_path": str(checkout / path),
            "start_line": start,
            "end_line": end,
            "chunk_text": _source(checkout, path, start, end),
        }
        for path, start, end in filter(None, spans)
    ]


def frame_span(one, checkout):
    """(path, start, end) of the smallest function, method or class around the line
    of `one`, a MappedFrame in the project. If there is none, the lines around it.
    None if the traceback has no line for the frame, or one past the end of the file.
    """
    path, line = one.path, one.frame.line
    last = len(_lines(checkout / path))
    if not 1 <= line <= last:
        return None
    around = [
        (start, end) for start, end in _definition_lines(checkout / path) if start <= line <= end
    ]
    if around:
        return path, *min(around, key=lambda lines: lines[1] - lines[0])
    return path, max(line - FRAME_CONTEXT_LINES, 1), min(line + FRAME_CONTEXT_LINES, last)


def _definition_lines(path):
    """The first and last line of every function and class in a file, decorators
    included. Empty for a file that is not Python, or not of this version.
    """
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return []
    return [
        _node_lines(node) for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
