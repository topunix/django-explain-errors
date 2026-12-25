"""Explain a recorded traceback with the package's own prompt, retrieval and
generation code.

That code takes a live exception. build_exception() makes one that has the
recorded frames, and recorded_text() has the package format it as it was recorded.
No code from the checkout is imported or run.
"""
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace, TracebackType
from unittest.mock import patch

from evals.real_world.tracebacks import is_library_file, parse_traceback
from evals.run import _capture_call, is_generation_failure


def build_exception(fixture, mapped, checkout):
    """An exception with the fixture's class name and message, whose traceback
    has the `mapped` frames. The project's frames are in `checkout`, the others
    where they were recorded.
    """
    tb = None
    for frame, path, _ in reversed(mapped):
        file = str(checkout / path) if path else frame.file
        # With -1 for the instruction, Python takes the line number given here
        # instead of looking it up in the frame's code.
        tb = TracebackType(tb, _live_frame(file, frame.function), -1, frame.line)
    # Not the real class, which may be the project's own, and which may want
    # other arguments or format its message differently (KeyError does).
    exception_class = type(fixture.expected_exception.rpartition(".")[2], (Exception,), {})
    return exception_class(fixture.exception_message).with_traceback(tb)


def _live_frame(file, function):
    """A frame object that says it is in `function` in `file`. The code it runs
    is the one line here.
    """
    code = compile("frame = _getframe()", file, "exec").replace(co_name=function)
    namespace = {"_getframe": sys._getframe}
    exec(code, namespace)
    return namespace["frame"]


@contextmanager
def recorded_text(fixture, mapped):
    """While active, format_traceback() in the package works on the fixture's
    recorded text, in place of text rendered from an exception's frames.

    It stands in for the `traceback` module there, so what to keep and what to
    cut is still decided by the package.
    """
    frames = [
        SimpleNamespace(filename=_file_for_truncation(frame, path), text=frame.text)
        for frame, path, _ in mapped
    ]
    formatting = SimpleNamespace(
        extract_tb=lambda tb: frames,
        format_list=lambda frames: [frame.text for frame in frames],
        format_exception_only=lambda *exception: [parse_traceback(fixture.traceback).ending],
        format_exception=lambda *exception: [fixture.traceback],
    )
    with patch("explain_errors.tracebacks.traceback", formatting):
        yield


def _file_for_truncation(frame, path):
    """A file name by which the package can tell whether a frame is a library's.
    On its own it only knows the library directories of the machine it runs on,
    and a project may itself have been installed in one.
    """
    if path:
        return path
    return "site-packages" if is_library_file(frame.file) else frame.file


def explain(middleware, fixture, mapped, exception):
    """The explanation of `exception`, or None if the model gave none."""
    with recorded_text(fixture, mapped):
        prompt = middleware._build_prompt(exception)
    return middleware._generate_explanation(prompt)


def record_call(middleware, fixture, mapped, exception, rag_enabled, run_index):
    """Explain `exception` once, under the current settings. Returns the fields
    that evals/run.py records for a call, except for "group" and "status_code":
    there is no request here.
    """
    start = time.perf_counter()
    explanation, captured = _capture_call(
        lambda: explain(middleware, fixture, mapped, exception)
    )
    call = {
        "fixture": fixture.name,
        "rag_enabled": rag_enabled,
        "run_index": run_index,
        "explanation": explanation,
        "traceback": captured["traceback"],
        "latency_seconds": time.perf_counter() - start,
        "prompt_tokens": captured["prompt_tokens"],
        "completion_tokens": captured["completion_tokens"],
        "generation_error": captured["generation_error"],
    }
    call["generation_failed"] = is_generation_failure(call)
    if rag_enabled:
        call["retrieval"] = captured["retrieval"]
    return call
