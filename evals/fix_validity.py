#!/usr/bin/env python
"""Does the fix an explanation suggests work? Two stages, run by hand after
evals/run.py. See evals/README.md for how to run them and evals/METHODOLOGY.md
for what they can and cannot show.

    python evals/fix_validity.py patch --results FILE --out FILE

asks a model, the patch writer, to turn each explanation in a results file
into edits. It needs the API key and never runs what the model wrote.
"""
import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.fixtures import FIXTURES_BY_NAME  # noqa: E402
from evals.judge import MAX_ATTEMPTS, create_with_retry, format_source_section  # noqa: E402
from evals.oracle_runner import fixture_app_digest, fixture_app_sources  # noqa: E402
from evals.run import (  # noqa: E402
    _git_sha,
    _setup_django,
    is_generation_failure,
    tally_generation,
)

# The explanation comes last, so that every call shares one cacheable prefix.
# Keep the reply shape in sync with parse_patch_reply.
PATCHER_PROMPT_TEMPLATE = """\
You turn an explanation of an error in a Django project into edits to the \
project's files. The files and the explanation are below. Someone else wrote \
the explanation; your job is to carry it out, not to improve on it.

## Rules

- Make only the change the explanation describes, including any import that \
change needs.
- Where the explanation gives code for the change, use that code, adjusted \
only as far as it takes to fit the file.
- If the explanation offers alternatives, make the one it recommends, or the \
first if it recommends none.
- Fix nothing the explanation does not mention, even if you can see that it \
is wrong.
- If the explanation describes no concrete change, report no fix. Do not \
work out a fix of your own.

## Reply format

Respond with ONLY a JSON object, no other text, in exactly this shape:

{{
  "fix_proposed": true,
  "edits": [
    {{"path": "app/module.py", "old": "text to replace", "new": "replacement text"}}
  ]
}}

- "path" is one of the file paths shown below. An edit cannot create a file.
- "old" is copied exactly from that file, whitespace included, and must \
occur exactly once in it. Include neighboring lines if you need to.
- "new" is the text that takes its place.
- Edits are applied in order, each to the result of the ones before it.

To report no fix, respond with {{"fix_proposed": false, "edits": []}}.

## Project files

{source}

## Explanation

{explanation}
"""

# The control arm's whole "explanation": it names the request and nothing else.
CONTROL_EXPLANATION_TEMPLATE = "The request {method} {url} fails."

# Reasoning tokens count toward the cap, so it is far above the size of a patch.
PATCHER_MAX_TOKENS = 16000
PATCHER_TIMEOUT_SECONDS = 120

EDIT_KEYS = ("path", "old", "new")


def build_source_section():
    """The fixture app's files as the patch writer sees them: the same text in
    every call. Sanitized, like all project source sent to an API, which
    redacts the secret key and the seeded email addresses.
    """
    from explain_errors.sanitize import sanitize_traceback

    return format_source_section(
        [
            (path, sanitize_traceback(content.decode("utf-8")))
            for path, content in fixture_app_sources().items()
        ]
    )


def build_patcher_prompt(explanation, source_section):
    """Takes nothing that identifies the fixture, so nothing can leak."""
    return PATCHER_PROMPT_TEMPLATE.format(source=source_section, explanation=explanation)


def parse_patch_reply(raw_text):
    """Return the reply's edits: an empty list when it reports no fix. Raises
    ValueError for a reply of any other shape than the prompt asks for.
    """
    try:
        reply = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"reply is not valid JSON: {exc}") from exc
    if not isinstance(reply, dict):
        raise ValueError("reply is not a JSON object")

    fix_proposed, edits = reply.get("fix_proposed"), reply.get("edits")
    if not isinstance(fix_proposed, bool):
        raise ValueError("fix_proposed is missing or not a boolean")
    if not isinstance(edits, list):
        raise ValueError("edits is missing or not a list")
    for i, edit in enumerate(edits):
        if not isinstance(edit, dict) or not all(
            isinstance(edit.get(key), str) for key in EDIT_KEYS
        ):
            raise ValueError(f"edits[{i}] is not an object with string path, old and new")
    if fix_proposed != bool(edits):
        raise ValueError(f"fix_proposed is {fix_proposed} but the reply has {len(edits)} edits")
    return [{key: edit[key] for key in EDIT_KEYS} for edit in edits]


def make_patch_writer(model):
    """Return a function that sends one prompt to `model` and returns the
    response.

    It borrows a middleware instance, which never handles a request, for the
    package's own client and its switch from max_tokens to
    max_completion_tokens. That switch is remembered on the instance and is not
    safe to race, so calls must be made one at a time.
    """
    from django.test import override_settings

    from explain_errors.middleware import ExplainErrorsMiddleware

    with override_settings(
        DEBUG=True,
        OPENAI_MODEL=model,
        OPENAI_MAX_TOKENS=PATCHER_MAX_TOKENS,
        OPENAI_TIMEOUT=PATCHER_TIMEOUT_SECONDS,
    ):
        middleware = ExplainErrorsMiddleware(get_response=None)
    # As for the judge: every retry is ours, so that it is counted.
    middleware.openai_client = middleware.openai_client.with_options(max_retries=0)

    return lambda prompt: middleware._create_completion([{"role": "user", "content": prompt}])


def write_patch(complete, prompt, sleep=time.sleep):
    """Ask the patch writer for one patch. Never raises: a call or a reply
    that fails is a `patcher_failed` record with the error.
    """
    # Filled in as each reply arrives, so a failure keeps what it cost.
    tokens = {"prompt_tokens": None, "completion_tokens": None}
    raw_reply, edits, error, retries = None, [], None, 0
    try:
        raw_reply, retries = create_with_retry(
            lambda: complete(prompt),
            MAX_ATTEMPTS,
            sleep,
            tokens,
            caller="patch writer",
            output_cap=f"PATCHER_MAX_TOKENS={PATCHER_MAX_TOKENS}",
        )
        edits = parse_patch_reply(raw_reply)
        status = "proposed" if edits else "no_fix_proposed"
    except Exception as exc:
        retries = getattr(exc, "retries", retries)
        status, error = "patcher_failed", str(exc)
    return {
        "status": status,
        "edits": edits,
        "error": error,
        "raw_reply": raw_reply,
        "retries": retries,
        **tokens,
    }


def _judge_answers(judgments):
    """{(fixture, run_index, arm): the judge's answers for that side}, without
    comparisons that were skipped or that the judge failed.
    """
    answers = {}
    for judgment in judgments:
        if (
            judgment.get("judge_failure")
            or judgment.get("judgment_skipped")
            or judgment.get("rag_on_is_a") is None
        ):
            continue
        rag_on, rag_off = ("a", "b") if judgment["rag_on_is_a"] else ("b", "a")
        key = (judgment.get("fixture"), judgment.get("run_index"))
        answers[(*key, "rag_on")] = judgment.get(rag_on) or {}
        answers[(*key, "rag_off")] = judgment.get(rag_off) or {}
    return answers


def plan_items(results):
    """One item per patch-writer call: each usable explanation in `results`,
    then a control for each fixture and run index. The judge's answers come
    along for the report, None where there is none.
    """
    calls = results.get("calls") or []
    answers = _judge_answers(results.get("judgments") or [])

    planned = [
        (
            call["fixture"],
            call.get("run_index"),
            "rag_on" if call.get("rag_enabled") else "rag_off",
            call["explanation"],
        )
        for call in calls
        if not is_generation_failure(call)
    ]
    for name, run_index in dict.fromkeys((c["fixture"], c.get("run_index")) for c in calls):
        fixture = FIXTURES_BY_NAME[name]
        explanation = CONTROL_EXPLANATION_TEMPLATE.format(method=fixture.method, url=fixture.url)
        planned.append((name, run_index, "control", explanation))

    items = []
    for name, run_index, arm, explanation in planned:
        judged = answers.get((name, run_index, arm), {})
        items.append(
            {
                "fixture": name,
                "group": FIXTURES_BY_NAME[name].group,
                "run_index": run_index,
                "arm": arm,
                "explanation": explanation,
                "judge_identifies_cause": judged.get("identifies_cause"),
                "judge_fix_would_work": judged.get("fix_would_work"),
            }
        )
    return items


def write_patches(results, results_name, model, complete):
    """Stage 1. Return the contents of the patches file."""
    source_section = build_source_section()
    items = plan_items(results)
    print(f"Asking {model} for {len(items)} patches...")
    for item in items:
        prompt = build_patcher_prompt(item["explanation"], source_section)
        item.update(write_patch(complete, prompt))
    print(dict(Counter(item["status"] for item in items)))
    return {
        "source_results": results_name,
        "source_git_sha": results.get("git_sha"),
        "source_generation": tally_generation(results.get("calls") or []),
        "git_sha": _git_sha(),
        "patcher_model": model,
        "patcher_prompt_sha256": hashlib.sha256(
            PATCHER_PROMPT_TEMPLATE.encode("utf-8")
        ).hexdigest(),
        "fixture_app_sha256": fixture_app_digest(),
        "items": items,
    }


def get_patcher_model():
    """EVAL_PATCHER_MODEL, or the generator's model when unset or empty."""
    from django.conf import settings

    return os.environ.get("EVAL_PATCHER_MODEL") or settings.OPENAI_MODEL


def _patch_command(args):
    results = json.loads(args.results.read_text(encoding="utf-8"))
    _setup_django()
    model = get_patcher_model()
    return write_patches(results, args.results.name, model, make_patch_writer(model))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    stages = parser.add_subparsers(dest="stage", required=True)
    patch = stages.add_parser("patch", help="turn explanations into edits (calls the API)")
    patch.add_argument("--results", type=Path, required=True, help="a file evals/run.py wrote")
    patch.set_defaults(command=_patch_command)
    for stage in (patch,):
        stage.add_argument("--out", type=Path, required=True, help="the JSON file to write")
    args = parser.parse_args(argv)

    # Before the stage runs, so that a bad path cannot lose paid-for replies.
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(args.command(args), indent=2), encoding="utf-8")
    print(f"Wrote {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
