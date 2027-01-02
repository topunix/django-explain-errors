"""Explain a recorded traceback with the package's own prompt, retrieval and
generation code.

That code takes a live exception. build_exception() makes one that has the
recorded frames, and recorded_text() has the package format it as it was recorded.
No code from the checkout is imported or run.
"""
import logging
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace, TracebackType
from unittest.mock import patch

from evals.real_world.arms import OFF, RETRIEVING_ARMS
from evals.real_world.pins import every_frame_pins, innermost_pins
from evals.real_world.tracebacks import is_library_file, parse_traceback
from evals.run import _capture_call, is_generation_failure, spans_intersect
from explain_errors.rag.retriever import format_chunks_for_prompt

logger = logging.getLogger(__name__)

# The arms that pin source, and what they pin.
PINS = {
    "b1": innermost_pins,
    "b2": every_frame_pins,
    "c1": innermost_pins,
    "c2": every_frame_pins,
}

# The most characters of the prompt that the pins of a call can take up, all
# together, with the section's heading and their own headers. The package's note of
# a cut comes on top. What is retrieved has its own limit, that of the package.
PIN_MAX_CHARS = 6000

# How the package begins the section.
SOURCE_HEADING = "Relevant project source:\n\n"


def arm_pins(arm, mapped, checkout):
    """The chunks that `arm` puts in the prompt ahead of what is retrieved."""
    return PINS[arm](mapped, checkout) if arm in PINS else []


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


@contextmanager
def surviving_retrieval_failure():
    """While active, the middleware gets no chunks if retrieval fails, and so goes on
    to format the source section, which it would otherwise leave out.
    """
    from explain_errors import middleware

    package_retrieve = middleware.retrieve_chunks

    def retrieve(exception):
        try:
            return package_retrieve(exception)
        except Exception as exc:  # as in the middleware, which would drop the pins too
            logger.warning("RAG retrieval failed, falling back to the pins: %s", exc)
            return []

    with patch.object(middleware, "retrieve_chunks", retrieve):
        yield


def without_retrieval():
    """A patch that has the middleware get no chunks, and not call the package's
    retrieval: no query is embedded and no index is read.
    """
    return patch("explain_errors.middleware.retrieve_chunks", lambda exception: [])


def _span(chunk):
    return chunk["file_path"], chunk["start_line"], chunk["end_line"]


def without_pinned(retrieved, pins):
    """The `retrieved` chunks that share no file and line with any of `pins`."""
    pinned = [_span(pin) for pin in pins]
    return [
        chunk for chunk in retrieved
        if not any(spans_intersect(_span(chunk), span) for span in pinned)
    ]


def format_source(pins, chunks, max_chars):
    """The source section with `pins`, cut at PIN_MAX_CHARS, and then `chunks`, cut
    where the package cuts them if they are alone in a section of `max_chars`.
    Without pins, it is the package's own.
    """
    if not pins:
        return format_chunks_for_prompt(chunks, max_chars)
    section = format_chunks_for_prompt(pins, PIN_MAX_CHARS)
    if max_chars > len(SOURCE_HEADING):  # else the cut is in the heading
        retrieved = format_chunks_for_prompt(chunks, max_chars)[len(SOURCE_HEADING):]
        if retrieved:
            section += f"\n\n{retrieved}"
    return section


def explain(middleware, fixture, mapped, checkout, exception, pins=(), retrieving=True):
    """The explanation of `exception`, or None if the model gave none, and the
    chunks that the prompt for it carried (see carried_chunks()), `pins` first.
    Without pins, the prompt is the package's own. If not `retrieving`, the pins are
    all that its source section has.
    """
    parts = []  # the chunks of the source section and their limit, pins first

    def format_section(retrieved, max_chars):
        chunks = without_pinned(retrieved, pins)
        parts.extend([(pins, PIN_MAX_CHARS), (chunks, max_chars)])
        return format_source(pins, chunks, max_chars)

    # Not called if RAG is off, or if retrieval failed and there are no pins.
    formatting = patch("explain_errors.middleware.format_chunks_for_prompt", format_section)
    if not retrieving:
        retrieval = without_retrieval()
    elif pins:
        retrieval = surviving_retrieval_failure()
    else:
        retrieval = nullcontext()
    with recorded_text(fixture, mapped), retrieval, formatting:
        prompt = middleware._build_prompt(exception)
    # Not in format_section(), where the middleware would catch an error in it.
    context = [
        carried for chunks, limit in parts for carried in carried_chunks(chunks, limit, checkout)
    ]
    return middleware._generate_explanation(prompt), context


def carried_chunks(chunks, max_chars, checkout):
    """Yield, for each of `chunks` with text in the section that the package
    makes of them alone, its path in the checkout, its lines and that text. The section
    is cut at `max_chars`. The text of a chunk that is cut there ends as the
    section does, with the package's own note of it, and later ones are left out.
    """
    section = format_chunks_for_prompt(chunks, max_chars)
    for count, chunk in enumerate(chunks, start=1):
        # With this chunk as the last one, an uncut section ends with its text.
        end = len(format_chunks_for_prompt(chunks[:count], sys.maxsize))
        start = end - len(chunk["chunk_text"])
        if start >= max_chars:
            return
        yield {
            "path": _relative_path(chunk, checkout),
            "start_line": chunk["start_line"],
            "end_line": chunk["end_line"],
            "text": section[start:end] if end <= max_chars else section[start:],
        }


def _relative_path(chunk, checkout):
    return Path(chunk["file_path"]).relative_to(checkout).as_posix()


def record_call(middleware, fixture, mapped, checkout, exception, arm, run_index):
    """Explain `exception` once in `arm`, under the current settings. Returns the
    fields that evals/run.py records for a call, except for "group" and
    "status_code": there is no request here. It also has "arm", in any arm but OFF
    "context", the chunks that its prompt carried, and in one with pins "pinned",
    the [path, start, end] of each pin. Its "retrieval" is None if retrieval failed,
    and always in an arm that pins source and does not retrieve.
    """
    pins = arm_pins(arm, mapped, checkout)
    start = time.perf_counter()
    (explanation, context), captured = _capture_call(
        lambda: explain(
            middleware, fixture, mapped, checkout, exception, pins,
            retrieving=arm in RETRIEVING_ARMS,
        )
    )
    call = {
        "fixture": fixture.name,
        "arm": arm,
        "rag_enabled": arm != OFF,
        "run_index": run_index,
        "explanation": explanation,
        "traceback": captured["traceback"],
        "latency_seconds": time.perf_counter() - start,
        "prompt_tokens": captured["prompt_tokens"],
        "completion_tokens": captured["completion_tokens"],
        "generation_error": captured["generation_error"],
    }
    call["generation_failed"] = is_generation_failure(call)
    if call["rag_enabled"]:
        call["retrieval"] = captured["retrieval"]
        call["context"] = context
    if arm in PINS:
        call["pinned"] = [
            [_relative_path(pin, checkout), pin["start_line"], pin["end_line"]] for pin in pins
        ]
    return call
