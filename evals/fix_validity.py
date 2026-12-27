#!/usr/bin/env python
"""Does the fix an explanation suggests work? Two stages, run by hand after
evals/run.py. See evals/README.md for how to run them and evals/METHODOLOGY.md
for what they can and cannot show.

    python evals/fix_validity.py patch --results FILE --out FILE

asks a model, the patch writer, to turn each explanation in a results file
into edits. It needs the API key and never runs what the model wrote.

    python evals/fix_validity.py verify --patches FILE --out FILE

applies each patch to a copy of the fixture app, runs that fixture's oracle
and prints the report. It needs no API key and no network.
"""
import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:  # run as a script
    sys.path.insert(0, str(REPO_ROOT))

from evals.fixtures import FIXTURES_BY_NAME  # noqa: E402
from evals.judge import MAX_ATTEMPTS, create_with_retry, format_source_section  # noqa: E402
from evals.oracle_runner import (  # noqa: E402
    EditError,
    check_syntax,
    find_once,
    fixture_app_digest,
    fixture_app_sources,
    run_oracle,
)
from evals.run import (  # noqa: E402
    _git_sha,
    _setup_django,
    is_generation_failure,
    tally_generation,
)

# The explanation comes last, so that every call in a mode shares one cacheable
# prefix. Keep the reply shape in sync with parse_patch_reply.
_PROMPT_TEMPLATE = """\
You turn an explanation of an error in a Django project into edits to the \
project's files. The files and the explanation are below. Someone else wrote \
the explanation; your job is to carry it out, not to improve on it.

## Rules

{rules}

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

ADAPTED_RULES = """\
- Make only the change the explanation describes, including any import that \
change needs.
- Where the explanation gives code for the change, use that code, adjusted \
only as far as it takes to fit the file.
- If the explanation offers alternatives, make the one it recommends, or the \
first if it recommends none.
- Fix nothing the explanation does not mention, even if you can see that it \
is wrong.
- If the explanation describes no concrete change, report no fix. Do not \
work out a fix of your own."""

LITERAL_RULES = """\
- Make only the change the explanation describes. Add an import only if the \
explanation mentions it.
- Use the explanation's code exactly as written. Do not correct or \
substitute any name, field, argument, query, path or placeholder, even if it \
does not exist in the project.
- Change nothing in that code but its indentation and its position in the file.
- Where the explanation gives only prose, carry it out using the names the \
explanation uses.
- If the explanation offers alternatives, make the one it recommends, or the \
first if it recommends none.
- Fix nothing the explanation does not mention, even if you can see that it \
is wrong.
- If the explanation describes no concrete change, report no fix. Do not \
work out a fix of your own."""

# Two ways to carry out an explanation, told apart only by the prompt's rules.
# See "The two modes" in evals/METHODOLOGY.md.
PATCHER_PROMPT_TEMPLATES = {
    "adapted": _PROMPT_TEMPLATE.replace("{rules}", ADAPTED_RULES),
    "literal": _PROMPT_TEMPLATE.replace("{rules}", LITERAL_RULES),
}

# The control arm's whole "explanation": it names the request and nothing else.
CONTROL_EXPLANATION_TEMPLATE = "The request {method} {url} fails."

# Reasoning tokens count toward the cap, so it is far above the size of a patch.
PATCHER_MAX_TOKENS = 16000
PATCHER_TIMEOUT_SECONDS = 120

EDIT_KEYS = ("path", "old", "new")

# {label: (arm, mode)}, in the order the report shows them.
REPORT_ROWS = {
    "rag_on adapted": ("rag_on", "adapted"),
    "rag_on literal": ("rag_on", "literal"),
    "rag_off adapted": ("rag_off", "adapted"),
    "rag_off literal": ("rag_off", "literal"),
    "control": ("control", "adapted"),  # the judge never sees this one
}

# Items the harness failed on, not the explanation. Each status is counted in a
# column of its own and in nothing else.
EXCLUDED_STATUSES = ("patcher_failed", "blocked_by_redaction")

# A fix that swallows the exception and returns some text passes these. See
# "Fix-validity oracles" in evals/METHODOLOGY.md.
WEAK_ORACLES = ("none_attribute", "missing_profile", "missing_post_key")


class RedactionError(ValueError):
    """An edit copied from a sanitized file has no equivalent for the real one."""


def load_sources():
    """{path: (text, sanitized text)} for the fixture app's files. The patch
    writer sees the second one. Like all project source sent to an API it is
    sanitized, which redacts the secret key and the seeded email addresses.
    """
    from explain_errors.sanitize import sanitize_traceback

    texts = {path: content.decode("utf-8") for path, content in fixture_app_sources().items()}
    return {path: (text, sanitize_traceback(text)) for path, text in texts.items()}


def build_source_section():
    """The fixture app's files as the patch writer sees them: the same text in
    every call.
    """
    return format_source_section(
        [(path, sanitized) for path, (_, sanitized) in load_sources().items()]
    )


def build_patcher_prompt(mode, explanation, source_section):
    """Takes nothing that identifies the fixture, so nothing can leak."""
    return PATCHER_PROMPT_TEMPLATES[mode].format(source=source_section, explanation=explanation)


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
        raw_reply, retries, _ = create_with_retry(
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


def restore_redacted(edits, sources):
    """Return `edits`, whose text was copied from the sanitized files, as edits
    to the real ones. `sources` is what `load_sources` returns. Raises
    RedactionError for an edit that cannot be translated.
    """
    sources = dict(sources)
    restored = []
    for edit in edits:
        path, old, new = (edit[key] for key in EDIT_KEYS)
        real, sanitized = sources.get(path, ("", ""))
        try:
            start = find_once(path, sanitized, old)
        except EditError:
            pass  # the patch writer's mistake, which the verify stage reports
        else:
            real_old, real_new = _restore_edit(path, old, new, start, real, sanitized)
            # The next edit applies to the result of this one, in both texts.
            sources[path] = (
                real.replace(real_old, real_new, 1),
                sanitized.replace(old, new, 1),
            )
            old, new = real_old, real_new
        restored.append({"path": path, "old": old, "new": new})
    return restored


def _restore_edit(path, old, new, start, real, sanitized):
    """Return `old`, found at `start` in the text `sanitized`, and `new`, with
    each redacted line as it reads in the text `real`.
    """
    real_lines, sanitized_lines = real.split("\n"), sanitized.split("\n")
    if len(real_lines) != len(sanitized_lines):
        raise RedactionError(f"{path}: redaction changed the number of lines")
    if old in real:
        return old, new  # copied from text that was not redacted

    first = sanitized.count("\n", 0, start)
    originals = defaultdict(list)  # {redacted line: the real lines it stands for, in order}
    old_lines = []
    matched = zip(old.split("\n"), real_lines[first:], sanitized_lines[first:])
    for number, (line, real_line, sanitized_line) in enumerate(matched, first + 1):
        # An empty `line` is only the line break before or after the match.
        if line and real_line != sanitized_line:
            if line != sanitized_line:
                raise RedactionError(
                    f"{path}: text to replace covers only part of redacted line {number}: {old!r}"
                )
            originals[line].append(real_line)
            line = real_line
        old_lines.append(line)

    new_lines = new.split("\n")
    for i, line in enumerate(new_lines):
        if originals[line]:
            new_lines[i] = originals[line].pop(0)
    return "\n".join(old_lines), "\n".join(new_lines)


def restore_record(record, sources):
    """Return a `write_patch` record with its edits translated to the real
    files, and the reply's own under `reply_edits`.
    """
    reply_edits = record["edits"]
    try:
        edits = restore_redacted(reply_edits, sources)
    except RedactionError as exc:
        blocked = {"status": "blocked_by_redaction", "reason": str(exc), "edits": []}
        return {**record, **blocked, "reply_edits": reply_edits}
    return {**record, "edits": edits, "reply_edits": reply_edits}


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
    once per mode, then a control for each fixture and run index. The judge's
    answers come along for the report, None where there is none.
    """
    calls = results.get("calls") or []
    answers = _judge_answers(results.get("judgments") or [])

    def plan(name, run_index, arm, mode, explanation):
        judged = answers.get((name, run_index, arm), {})
        return {
            "fixture": name,
            "group": FIXTURES_BY_NAME[name].group,
            "run_index": run_index,
            "arm": arm,
            "mode": mode,
            "explanation": explanation,
            "judge_identifies_cause": judged.get("identifies_cause"),
            "judge_fix_would_work": judged.get("fix_would_work"),
        }

    items = []
    for call in calls:
        if not is_generation_failure(call):
            arm = "rag_on" if call.get("rag_enabled") else "rag_off"
            for mode in PATCHER_PROMPT_TEMPLATES:
                items.append(
                    plan(call["fixture"], call.get("run_index"), arm, mode, call["explanation"])
                )
    for name, run_index in dict.fromkeys((c["fixture"], c.get("run_index")) for c in calls):
        fixture = FIXTURES_BY_NAME[name]
        explanation = CONTROL_EXPLANATION_TEMPLATE.format(method=fixture.method, url=fixture.url)
        items.append(plan(name, run_index, "control", "adapted", explanation))
    return items


def write_patches(results, results_name, model, complete):
    """Stage 1. Return the contents of the patches file."""
    sources = load_sources()
    source_section = build_source_section()
    items = plan_items(results)
    print(f"Asking {model} for {len(items)} patches...")
    for item in items:
        prompt = build_patcher_prompt(item["mode"], item["explanation"], source_section)
        item.update(restore_record(write_patch(complete, prompt), sources))
    print(dict(Counter(item["status"] for item in items)))
    return {
        "source_results": results_name,
        "source_git_sha": results.get("git_sha"),
        "source_generation": tally_generation(results.get("calls") or []),
        "git_sha": _git_sha(),
        "patcher_model": model,
        "patcher_prompt_sha256": {
            mode: hashlib.sha256(template.encode("utf-8")).hexdigest()
            for mode, template in PATCHER_PROMPT_TEMPLATES.items()
        },
        "fixture_app_sha256": fixture_app_digest(),
        "items": items,
    }


def verify_item(item):
    """Return `item` with its patch tried out. An item with no patch comes back
    unchanged. Never raises, so that no one patch can stop the batch.
    """
    if item["status"] != "proposed":
        return item
    edits = [[edit[key] for key in EDIT_KEYS] for edit in item["edits"]]
    parses = None  # unknown, if checking it is what fails
    try:
        parses = check_syntax(edits)
        verified, reason = run_oracle(item["fixture"], edits)
    except ValueError as exc:
        # EditError, or text no file can hold: a NUL in a path, half a surrogate pair.
        return {**item, "status": "patch_failed", "reason": str(exc)}
    except Exception as exc:
        verified, reason = False, f"the oracle runner failed: {exc!r}"
    return {
        **item,
        "status": "patch_applied",
        "verified": verified,
        "reason": reason,
        "parses": parses,
    }


def verify_patches(patches):
    """Stage 2. Return the contents of the results file: `patches` with every
    item tried out, plus the report's counts.
    """
    digest = fixture_app_digest()
    if patches["fixture_app_sha256"] != digest:
        raise SystemExit(
            "The patches were written for another version of evals/fixture_app/ "
            f"(sha256 {patches['fixture_app_sha256']}, now {digest}). Run the patch stage again."
        )
    # Files from before there were two modes name none.
    items = [{"mode": "adapted", **item} for item in patches["items"]]
    with ThreadPoolExecutor(max_workers=os.cpu_count() or 1) as pool:
        items = list(pool.map(verify_item, items))
    return {
        **patches,
        "verify_git_sha": _git_sha(),
        "items": items,
        "report": build_report(items),
    }


def build_report(items):
    """Raw counts for the report. Items with one of EXCLUDED_STATUSES are
    counted under that status and nowhere else.
    """
    rows = {
        label: [item for item in items if (item["arm"], item["mode"]) == row]
        for label, row in REPORT_ROWS.items()
    }
    counted = {label: _not_excluded(row_items) for label, row_items in rows.items()}
    fixtures = {}
    for name in FIXTURES_BY_NAME:
        counts = {
            label: _verified_of([item for item in row_items if item["fixture"] == name])
            for label, row_items in counted.items()
        }
        if any(count["attempted"] for count in counts.values()):
            fixtures[name] = {"weak_oracle": name in WEAK_ORACLES, **counts}
    return {
        "arms": {
            label: {
                group: _tally_row(
                    label, [item for item in row_items if group in (item["group"], "all")]
                )
                for group in ("A", "B", "all")
            }
            for label, row_items in rows.items()
        },
        "fixtures": fixtures,
        "judge_vs_oracle": {
            label: _judge_vs_oracle(row_items)
            for label, row_items in counted.items()
            if label != "control"
        },
    }


def _not_excluded(items):
    return [item for item in items if item["status"] not in EXCLUDED_STATUSES]


def _is_verified(item):
    return item.get("verified") is True


def _does_not_parse(item):
    return False in (item.get("parses") or {}).values()


def _verified_of(items):
    return {"verified": sum(map(_is_verified, items)), "attempted": len(items)}


def _tally_row(label, items):
    counted = _not_excluded(items)
    applied = [item for item in counted if item["status"] == "patch_applied"]
    explained = Counter(item["judge_identifies_cause"] for item in counted)
    return {
        "explanations": len(counted),
        # None: the judge never sees the control arm.
        "explained": None if label == "control" else explained[True],
        "explained_unknown": None if label == "control" else explained[None],
        "fix_proposed": sum(item["status"] != "no_fix_proposed" for item in counted),
        "patch_applied": len(applied),
        "does_not_parse": sum(map(_does_not_parse, applied)),
        # Results files from before this was recorded have no answer.
        "does_not_parse_unknown": sum(item.get("parses") is None for item in applied),
        "verified": sum(map(_is_verified, counted)),
        **{status: sum(item["status"] == status for item in items) for status in EXCLUDED_STATUSES},
    }


def _judge_vs_oracle(items):
    """The judge's fix_would_work against the oracle, for the items that have
    both: an applied patch and an answer from the judge. The rest are counted
    as left out.
    """
    applied = [item for item in items if item["status"] == "patch_applied"]
    counts = Counter((item["judge_fix_would_work"], _is_verified(item)) for item in applied)
    return {
        "explanations": len(items),
        "judge_yes": {"verified": counts[True, True], "not_verified": counts[True, False]},
        "judge_no": {"verified": counts[False, True], "not_verified": counts[False, False]},
        "left_out_no_applied_patch": len(items) - len(applied),
        "left_out_no_judge_answer": counts[None, True] + counts[None, False],
    }


def _table_row(*cells):
    return "| " + " | ".join(map(str, cells)) + " |"


def format_report(results):
    """The report as Markdown, for a terminal and for a workflow summary."""
    report = results["report"]
    sections = (
        _format_arms(results, report["arms"]),
        _format_fixtures(report["fixtures"]),
        _format_judge_vs_oracle(report["judge_vs_oracle"]),
    )
    return "\n\n".join("\n".join(lines) for lines in sections)


def _format_arms(results, arms):
    generation = results["source_generation"]
    lines = [
        "## Fix validity",
        "",
        f"- Source results: `{results['source_results']}`, git SHA `{results['source_git_sha']}`",
        f"- Patch writer: `{results['patcher_model']}`, git SHA `{results['git_sha']}`",
        f"- Calls in the source results with no explanation to patch: {generation['failures']} "
        f"of {generation['calls']}",
        "",
        "Raw counts. `Explained` is the judge's `identifies_cause` and is provisional: the "
        "judge is not calibrated. An adapted patch may fit the explanation's code to the project; "
        "a literal one uses it exactly as written. An excluded item is counted in its own column "
        "only: the patch writer failed on it, or its patch edits text that was redacted.",
        "",
        "| Arm and mode | Group | Explanations | Explained (provisional) | Fix proposed "
        "| Patch applied | Does not parse | Verified | Patcher failed (excluded) "
        "| Blocked by redaction (excluded) |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for label, groups in arms.items():
        for group, row in groups.items():
            explained = "n/a"
            if row["explained"] is not None:
                explained = f"{row['explained']} ({row['explained_unknown']} unknown)"
            does_not_parse = row["does_not_parse"]
            if row["does_not_parse_unknown"]:
                does_not_parse = f"{does_not_parse} ({row['does_not_parse_unknown']} unknown)"
            lines.append(
                _table_row(
                    label,
                    group,
                    row["explanations"],
                    explained,
                    row["fix_proposed"],
                    row["patch_applied"],
                    does_not_parse,
                    row["verified"],
                    *(row[status] for status in EXCLUDED_STATUSES),
                )
            )
    return lines


def _format_fixtures(fixtures):
    lines = [
        "### Verified out of attempted, per fixture",
        "",
        _table_row("Fixture", *REPORT_ROWS),
        "|---" * (1 + len(REPORT_ROWS)) + "|",
    ]
    for name, row in fixtures.items():
        weak = " (weak oracle)" if row["weak_oracle"] else ""
        cells = [f"{row[label]['verified']} of {row[label]['attempted']}" for label in REPORT_ROWS]
        lines.append(_table_row(f"`{name}`{weak}", *cells))
    lines += [
        "",
        "Attempted counts every explanation except the excluded ones. A weak oracle also passes "
        "a fix that swallows the exception and returns some text.",
    ]
    return lines


def _format_judge_vs_oracle(tables):
    lines = [
        "### Judge versus oracle",
        "",
        "The judge's `fix_would_work` against the oracle, where the oracle ran. A disagreement "
        "can come from the patch writer as well as from the judge.",
    ]
    for label, table in tables.items():
        no_patch, no_answer = table["left_out_no_applied_patch"], table["left_out_no_judge_answer"]
        lines += [
            "",
            f"#### {label}",
            "",
            "| Judge says | Verified | Not verified |",
            "|---|---|---|",
        ]
        for answer, row in (("would work", table["judge_yes"]), ("would not", table["judge_no"])):
            lines.append(_table_row(answer, row["verified"], row["not_verified"]))
        lines += [
            "",
            f"Left out: {no_patch + no_answer} of {table['explanations']} explanations "
            f"({no_patch} with no applied patch, {no_answer} with no answer from the judge).",
        ]
    return lines


def get_patcher_model():
    """EVAL_PATCHER_MODEL, or the generator's model when unset or empty."""
    from django.conf import settings

    return os.environ.get("EVAL_PATCHER_MODEL") or settings.OPENAI_MODEL


def _patch_command(args):
    results = json.loads(args.results.read_text(encoding="utf-8"))
    _setup_django()
    model = get_patcher_model()
    return write_patches(results, args.results.name, model, make_patch_writer(model))


def _verify_command(args):
    results = verify_patches(json.loads(args.patches.read_text(encoding="utf-8")))
    print(format_report(results))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    stages = parser.add_subparsers(dest="stage", required=True)
    patch = stages.add_parser("patch", help="turn explanations into edits (calls the API)")
    patch.add_argument("--results", type=Path, required=True, help="a file evals/run.py wrote")
    patch.set_defaults(command=_patch_command)
    verify = stages.add_parser("verify", help="try each patch and print the report")
    verify.add_argument("--patches", type=Path, required=True, help="a file the patch stage wrote")
    verify.set_defaults(command=_verify_command)
    for stage in (patch, verify):
        stage.add_argument("--out", type=Path, required=True, help="the JSON file to write")
    args = parser.parse_args(argv)

    # Before the stage runs, so that a missing directory cannot lose paid-for replies.
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(args.command(args), indent=2), encoding="utf-8")
    print(f"Wrote {args.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
