# Eval harness

Does showing the model your project's source code produce more accurate error
explanations than the traceback alone? This harness measures that.

django-explain-errors can explain an exception in two modes:

- **RAG-off:** the model sees the Django traceback (sanitized and
  truncated) plus a fixed instruction prompt, and no project source. It has
  to guess what the surrounding code looks like.
- **RAG-on:** the model also sees excerpts of your project's source, found
  by meaning (vector similarity, not keyword matching) in a local index.
  The search query is the exception type, its message, and the code around
  the failing line.

The harness triggers 15 known failures in a small fixture blog app, collects
both explanations for each, and asks an independent judge model to pick the
better one and answer specific questions: did it find the cause, point to
the fix location, propose a working fix, avoid fabricated details, and
explain it for a learner. The goal is to show whether RAG is worth enabling,
and for which kinds of errors.

**TL;DR**

- **Result:** RAG-on won 35 of 43 scored comparisons (5 RAG-off, 3 ties, 3 runs).
  Measured before the fixture leakage audit; not comparable with later runs
  (see Results).
- **Fixes that work as written:** RAG-on 40 and 41 of 45, RAG-off 25 and 22
  (two runs, no judge involved; see [Fix validity](#fix-validity)).
- **Biggest gains:** `points_to_fix_location` and `no_fabrication`.
- **Latency:** p50 2.22s RAG-on vs 2.12s RAG-off.
- **Cost:** about $1.37 per `--runs 3` pass, mostly the judge.
- **Newer run:** see [Current baseline (provisional)](#current-baseline-provisional).

A real run is **not** part of the test suite: it costs money, hits two real
APIs, and is nondeterministic. `python -m django test tests` covers the
harness code with every model call mocked, and runs the fix-validity oracles,
which need no model. Nothing here is imported by `explain_errors/`.

## How RAG-on retrieves source

- **Chunking:** Python files are split into top-level functions and
  classes. Templates and text files (.html, .txt), and any Python file
  that cannot be parsed or has no top-level functions or classes, are
  split into 80-line windows with 20 lines of overlap.
- **Index:** each chunk is sanitized, embedded, and stored in sqlite-vec.
- **Query:** the exception type, message, and 5 lines of source on each
  side of the innermost project frame, sanitized and embedded the same way.
- **Selection:** the 4 nearest chunks (configurable via
  `EXPLAIN_ERRORS_RAG_TOP_K`) by vector distance, keeping at most one chunk
  per file.
- **Prompt:** the chunks are appended after the traceback under a
  "Relevant project source:" heading.
- **Budget:** traceback plus source is capped at 6000 characters by
  default; source beyond that is truncated. Set via
  `EXPLAIN_ERRORS_RAG_MAX_PROMPT_CHARS`.

## What it costs

Measured on one `--runs 3` pass: `gpt-4o-mini` generator (the pre-migration
baseline, Evals #9), `anthropic/claude-sonnet-5` judge via OpenRouter. The
same pass with a `gpt-6-luna` generator (results file `20261022T005116Z.json`,
commit 6c01b59) had a generator cost of $0.0150 against $0.0195 for
`gpt-4o-mini`. The table below is the `gpt-4o-mini` run (Evals #9).

| Component | Calls | Cost |
|---|---|---|
| Embeddings | ~24 chunks per run, plus 1 per RAG-on call | under $0.001 |
| Generator | 90 | ~$0.02 |
| Judge | 45 (108k in / 114k out tokens) | $1.36 |
| **Total** | | **~$1.37** |

The judge is the real cost. It writes a claim list per explanation, not a
short verdict, and output tokens are priced 5x input ($10.00 vs $2.00 per
1M tokens for this judge model). Cost scales linearly with `--runs` and
there is no cap, so `--runs 20` is real money. The harness prints the
generator/judge split at the end of every run.

## Environment variables

The harness needs three sets of credentials. It never reuses the
generator's settings for the judge, deliberately. The maintainer's plan is
to point the judge at a different provider (OpenRouter) than the
generator, and mixing them would defeat the point of an independent judge.

**Generator** (used by the fixture app's middleware, same as production):

| Variable | Purpose |
|---|---|
| `OPENAI_API_KEY` | required |
| `OPENAI_BASE_URL` | optional, for an OpenAI-compatible endpoint |
| `OPENAI_MODEL` | optional, defaults to `gpt-6-luna` (read by `evals/fixture_app/settings.py`; an empty value also means the default) |

**Judge** (independent client, see `evals/judge.py`):

| Variable | Purpose |
|---|---|
| `EVAL_JUDGE_API_KEY` | required |
| `EVAL_JUDGE_BASE_URL` | e.g. an OpenRouter URL |
| `EVAL_JUDGE_MODEL` | required, e.g. an OpenRouter model slug |

`EVAL_JUDGE_BASE_URL` and `EVAL_JUDGE_MODEL` go together. They can point at
either of these:

| Route | `EVAL_JUDGE_BASE_URL` | `EVAL_JUDGE_MODEL` |
|---|---|---|
| OpenRouter | `https://openrouter.ai/api/v1` | `anthropic/claude-sonnet-5` |
| Anthropic API | `https://api.anthropic.com/v1/` | `claude-sonnet-5` |

A results file records the judge's name. A saved file can only be judged again
under the name it records, even if another name is the same model, unless every
pair is judged again (see [Judging a saved file again](#judging-a-saved-file-again)).

**RAG embeddings** reuse the generator's `OPENAI_API_KEY` /
`OPENAI_BASE_URL`, same as production (`explain_errors.rag`).

**Patch writer** (only for `evals/fix_validity.py patch`, see
[Checking fix validity](#checking-fix-validity)) reuses the generator's
`OPENAI_API_KEY` / `OPENAI_BASE_URL`:

| Variable | Purpose |
|---|---|
| `EVAL_PATCHER_MODEL` | optional, defaults to the generator's model (`OPENAI_MODEL`, else `gpt-6-luna`; an empty value also means the default) |

## Running it

From the repo root, with the package's own dependencies installed plus the
`[rag]` extra (`pip install -e ".[rag]"`):

```bash
export OPENAI_API_KEY=...
export EVAL_JUDGE_API_KEY=...
export EVAL_JUDGE_BASE_URL=https://openrouter.ai/api/v1
export EVAL_JUDGE_MODEL=anthropic/claude-...   # any model, just not the generator's

python evals/run.py
```

Each run:

1. Deletes and recreates the fixture app's SQLite database, then seeds it
   (`evals/fixture_app/seed.py`), so fixture URLs that assume specific
   row ids stay reliable.
2. Rebuilds the RAG index against `evals/fixture_app/` (via the existing
   `build_error_index` management command's underlying `build_index()`).
3. Hits every fixture URL twice: once with `EXPLAIN_ERRORS_RAG_ENABLED=False`,
   once with it `True`.
4. Asks the judge to compare the two explanations for each fixture, with
   which one it sees as "A" randomized per comparison.
5. Writes `evals/results/<timestamp>.json` (git-ignored) with every call,
   every judgment, the generator and judge model names, the git SHA, the
   seed, wall-clock seconds per phase (`timing`), and judge retries (per
   judgment as `retries`, of which `in_flight_retries` waited for the in-flight
   budget, and `judge_retries_total`).
6. Prints a summary.

It exits with status 1 if any comparison ended as a judge failure, after the
results file is written and the summary printed. Pairs skipped for a generation
failure do not change the exit status.

### `--runs N`

Repeats every fixture `N` times (default 1), since explanations and judge
verdicts are nondeterministic. Costs scale linearly (`--runs 5` is five
times the cost above). Higher `--runs` narrows the win-count noise; it does
not change what a single call costs.

### `--fixture NAME`

Runs only the named fixture (see `evals/fixtures.py` for the list), for
debugging one failure without paying for the other 14. Repeat the flag to
run a few: `--fixture bad_lookup --fixture missing_fk`.

### `--judge-concurrency N`

Judge comparisons in flight at once (default 8). `1` judges one at a time.
Only the judge phase is concurrent. The generator phase stays sequential,
because `_capture_call` patches `explain_errors.middleware.sanitize_traceback`
and attaches a handler to the shared `explain_errors` logger, and because
the generator latency numbers would otherwise include contention.

Each comparison's A/B position is drawn from the rng up front, in fixture
then run order, before any judge call is made, and judgments are returned
in that same order. Position randomization and result order are therefore
the same at any N. Verdicts can still differ between runs, since the judge
is nondeterministic.

Judge calls that hit a rate limit (429), a timeout, a dropped connection,
or a 5xx, and calls that succeed but return no content (none, or only
whitespace) without hitting the output cap, are retried with exponential
backoff and jitter, up to 5 calls in total across all of these. A comparison
that exhausts its retries is recorded as a judge failure; when the last reply
was empty, the error says the judge returned no content, with the number of
attempts and the last `finish_reason` if there was one. A comparison's judge
token counts are the sum over every attempt that reported usage, empty replies
included. The judge client is built with `max_retries=0`, so every retry is
done and counted by the harness. If retries come from rate limits or timeouts,
lower `--judge-concurrency`.

One kind of HTTP 402 is also retried. OpenRouter sends it, with
`error.metadata.limit_source` set to `openrouter_in_flight_budget`, when the
credit reserved by the requests already in flight leaves no room for another one.
The harness waits as long as the `Retry-After` header asks, but at least 1 and at
most 60 seconds, plus up to a second of jitter. Without a usable header it backs
off as above. These waits are queueing rather than faults: they have a cap of
their own (`IN_FLIGHT_MAX_RETRIES`, 20 per comparison) and do not count toward
the 5 calls. A comparison that reaches the cap is a judge failure whose error
names the in-flight budget. If there are many, lower `--judge-concurrency`. Every
other 402, such as an exhausted balance or key limit, fails at once.

Each judge call caps output at `JUDGE_MAX_TOKENS` (32000, in
`evals/judge.py`). Without a cap the provider reserves credit for the judge
model's full output allowance on every in-flight call, which at the default
concurrency can fail with HTTP 402 on a small balance. Observed judge
replies reach about 12k completion tokens; a reply that hits the cap is
recorded as a judge failure without a retry, whether or not it has any
content.

### `--seed N`

Seeds the A/B position draws so two runs assign the same sides. Unset by
default (positions differ each run). The seed only fixes which explanation
the judge sees as "A"; generator and judge outputs are still
nondeterministic, so a seed makes position bias comparable between runs,
not the verdicts identical. The value used is written to the results JSON
as `seed` (`null` when unset).

## Running in CI

The `Evals` workflow (`.github/workflows/evals.yml`) runs the harness on
demand. It never runs on push, pull request, or a schedule, because every
run spends real money.

The runner is pinned to `ubuntu-24.04` rather than `ubuntu-latest`, so results stay comparable when `ubuntu-latest` moves to Ubuntu 26 on 2026-10-19.

**Required secrets** (Settings > Secrets and variables > Actions > Secrets):

| Secret | Purpose |
|---|---|
| `OPENAI_API_KEY` | generator and embeddings |
| `EVAL_JUDGE_API_KEY` | judge (for example an OpenRouter key) |

**Required variables** (Settings > Secrets and variables > Actions > Variables):

| Variable | Purpose |
|---|---|
| `EVAL_JUDGE_BASE_URL` | judge endpoint, for example `https://openrouter.ai/api/v1` |
| `EVAL_JUDGE_MODEL` | judge model slug |

**Trigger a run:** Actions tab > Evals > Run workflow, then choose the
branch and inputs:

| Input | Default | Harness flag |
|---|---|---|
| `runs` | `3` | `--runs` |
| `fixture` | empty (all fixtures) | `--fixture`, passed only when set. One fixture name. |
| `seed` | empty (unseeded) | `--seed`, passed only when set. Must be an integer. |
| `judge_concurrency` | empty (the harness default, 8) | `--judge-concurrency`, passed only when set. Must be a positive integer. Lower it if judge requests are rate limited or wait for the in-flight budget. |
| `generator_model` | empty (default `gpt-6-luna`) | `OPENAI_MODEL` env var, read by the fixture app settings. Empty means the default. |

**Download results:** open the run page and use the Artifacts section
(`eval-results`, kept 90 days), or run
`gh run download <run-id> -n eval-results`. The run page also shows a short
summary parsed from the results JSON. A run with judge failures ends as a failed
job, with the count in the first line of that summary. Its results file is
uploaded all the same.

CI latency numbers are not comparable with local runs. Hosted runners differ
in CPU and network path, so compare latency only between CI runs.

## Checking fix validity

`evals/fix_validity.py` asks whether the fix an explanation suggests works,
by applying it and running the app. It starts from a results file that
`evals/run.py` wrote and has two stages. What each number can and cannot show
is in "Fix-validity pipeline" in METHODOLOGY.md.

```bash
export OPENAI_API_KEY=...
python evals/fix_validity.py patch \
  --results evals/results/20261224T023817Z.json \
  --out evals/results/fix_validity/patches.json

python evals/fix_validity.py verify \
  --patches evals/results/fix_validity/patches.json \
  --out evals/results/fix_validity/results.json
```

1. `patch` calls the API: twice per usable explanation, once in each mode, plus
   once per fixture and run index for the control arm. That is 225 calls for a
   `--runs 3` results file, made one at a time. It never applies or runs a
   patch. In `adapted` mode the patch writer may fit the explanation's code to
   the project; in `literal` mode it must use that code exactly as written.
2. `verify` needs no API key and no network. It applies each patch to a
   temporary copy of the fixture app, runs that fixture's oracle, prints the
   report and writes it, with every item, to `--out`. It refuses to run if
   `evals/fixture_app/` has changed since the patches were written.

`verify` runs code a model wrote, with your user's file and network access.
The oracle runner is not a sandbox (see its limits in METHODOLOGY.md), so
prefer the workflow, or a container, when that matters.

The report has a row for each arm and mode: `rag_on adapted`, `rag_on literal`,
`rag_off adapted`, `rag_off literal` and `control`. It has three parts, all raw
counts:

- **Fix validity**: per row and fixture group, how many explanations got a
  patch, how many patches applied, how many left a Python file that does not
  parse, and how many were verified. The last two columns count items that are
  excluded from everything else: the patch writer failed, or the patch edits
  text that was redacted from the source it was shown.
- **Verified out of attempted, per fixture**: one column per row above.
- **Judge versus oracle**: one table per row except `control`, over the items
  whose patch applied, with the number of items left out below it.

Compare `adapted` with `literal` to see how much the patch writer corrected.
`verify` also accepts a file from before there were two modes and counts its
items as `adapted`. Given an old results file instead of a patches file, it
prints the new report without running the patches again.

Use a results file made with the current fixture app. The pipeline records the
results file's git SHA but cannot tell whether the app has changed since.

Keep the output files out of `evals/results/` itself, for example in
`evals/results/fix_validity/` as above (also git-ignored):
`evals/spotcheck.py` reads the last JSON file in that directory.

**In CI:** Actions tab > Fix validity > Run workflow
(`.github/workflows/fix-validity.yml`, manual only):

| Input | Default | Meaning |
|---|---|---|
| `run_id` | required | The Evals run whose `eval-results` artifact to use: the number in the run page's URL |
| `patcher_model` | empty (the generator default, `gpt-6-luna`) | `EVAL_PATCHER_MODEL` |

It uses the `OPENAI_API_KEY` secret, in the `patch` job only. The `verify` job,
which runs the patched apps, has no secret and leaves no token in its checkout.
The report is on the run page, and the files are in the
`fix-validity-patches` and `fix-validity-results` artifacts, kept 90 days.

## Auditing real-world fixtures

`evals/real_world/` stores fixtures drawn from public projects. It is empty so
far. Before one is accepted, check that the source it is replayed against does
not give away the fix:

```bash
python evals/real_world/audit.py NAME
```

It downloads the project's source at a pinned commit, reads it without running
it, and calls no model. The format, the eligibility rules and what to do about
a finding are in "Real-world fixtures" in METHODOLOGY.md.

## Replaying real-world fixtures

```bash
export OPENAI_API_KEY=...
export EVAL_JUDGE_API_KEY=...
export EVAL_JUDGE_BASE_URL=https://openrouter.ai/api/v1
export EVAL_JUDGE_MODEL=anthropic/claude-...
python evals/real_world/run.py --runs 3
```

For each fixture this fetches and audits the source, builds its index, and
explains the recorded traceback `N` times in each arm, by default without RAG
and with it. Then the judge compares the two explanations of each pair. A `LEAK`
or `INVALID` finding stops the run before anything is paid for, and so do
missing credentials. The project's code is never run. With no fixtures, it says
so and exits.

- `--runs N`: calls per fixture and arm, default 1.
- `--arms LIST`: the arms to run, comma-separated and without spaces, default
  `off,a`. The first one is the baseline, and each of the others is judged against
  it. For example, `--arms a,c1,c2` compares `c1` with `a` and `c2` with `a`. A
  single arm needs `--no-judge`.
  - `off`: without RAG.
  - `a`: RAG as shipped.
  - `b1`: the pinned source of the innermost project frame, without retrieval.
  - `b2`: the pinned source of every project frame, without retrieval.
  - `c1`: `a`, plus the pinned source of the innermost project frame.
  - `c2`: `a`, plus the pinned source of every project frame.

  What is pinned, and where in the prompt, is under "The arms" in METHODOLOGY.md.
- `--fixture NAME`: only this fixture. Repeatable.
- `--allow-index-cost`: build an index even if its estimated cost is above $0.10.
- `--no-judge`: only explain. No judge credentials are needed.
- `--seed N`, `--judge-concurrency N`: as for `evals/run.py` (see
  [Running it](#running-it)).
- `--rejudge PATH`, `--rejudge-all`: explain nothing and judge a saved results
  file again (see [Judging a saved file again](#judging-a-saved-file-again)).

It uses the generator's and the judge's environment variables above, and needs
the `[rag]` extra and git. Indexes are cached, so a second run embeds only its queries.
Calls of `b1` and `b2` have no query to embed, but the index is built in a run of these
arms too.

The embedding provider limits tokens per minute, which two runs indexing at once
can pass. If it refuses an index build for its rate limit, the run waits 60
seconds and builds that fixture's index again, for at most 5 attempts in all, and
prints a line for each wait. Each retried attempt embeds the fixture again from
the start, so what the provider had accepted before it refused is paid for again.
The estimated cost and the $0.10 limit are for one attempt. The run stops after
the last attempt, and at once if the account is out of quota
(`insufficient_quota`) or for any other API error. A failed attempt leaves no
index file.

It writes `evals/results/real-world-<timestamp>.json` (git-ignored):

| Field | Meaning |
|---|---|
| `fixture_set` | Always `"real_world"`. |
| `git_sha`, `generator_model`, `embedding_model`, `runs`, `timestamp` | As in the synthetic results file. |
| `fixtures` | By name: `repo_url`; `commit`, the source used; `frames`, how many there are and are `mapped` to the source, and which are `unmapped`; `line_drift`, how many recorded lines match the source, and the `mismatches`; `index`, its size, estimated cost and whether it was reused. |
| `calls` | One per call, with the fields of the synthetic file except `group` and `status_code`. Each also has its `arm`. `rag_enabled` is true in every arm but `off`, and those calls also have `context`. Calls of `b1`, `b2`, `c1` and `c2` have `pinned`. Both are described below. `retrieval` is always `null` in `b1` and `b2`, which do not retrieve; that is not a failure. |

Unless it was run with `--no-judge`, the file also has:

| Field | Meaning |
|---|---|
| `judge_model`, `seed`, `timing` | As in the synthetic results file. |
| `judge_sources` | As in the synthetic results file, but only the fixed segments of each fixture's source, without the retrieved context that a comparison adds to them. |
| `judgments` | One per pair of calls, as in the synthetic file, `overlap` included, which is worked out from the fixed segments alone. `group` is `fix_in_traceback` or `fix_outside_traceback`. Each also has `candidate` and `baseline`, the arms it compares, and `source_added`, described below. With more than one comparison, all judgments of the first come before those of the second, and so on. |
| `tallies` | The counts below. If there is more than one comparison, an object with these counts for each, by a key that names both arms: `c1_vs_a`, `c2_vs_a`. |
| `rejudged_from` | Only in a file that `--rejudge` wrote. See [Judging a saved file again](#judging-a-saved-file-again). |

In judgments and tallies, `rag_on` is the candidate arm and `rag_off` is the
baseline, whether or not they had RAG (`rag_on_is_a`, `winner_side`,
`generation_failed_sides`). In the default comparison, `a` against `off`, that is
what the names say.

| Field of `tallies` | Meaning |
|---|---|
| `wins_by_group`, `question_yes_counts_by_group`, `claim_counts_by_group` | Wins and ties, yes answers per question, and claims, for each side. By group and `overall`. |
| `overlap_split` | `by_group`, the same split as the synthetic file's, and `unknown`, the comparisons it leaves out. |
| `skipped_pairs` | Pairs that were not judged because a call had no explanation. |
| `judge_failures`, `judge_retries`, `judge_in_flight_retries` | Comparisons without a usable verdict, repeated judge requests, and those of them that waited for the in-flight budget. |
| `generation` | `failures` out of `calls` that gave no explanation, both arms of the comparison together. |
| `retrieval` | `failures` out of the `calls` of both arms that were to retrieve, in which retrieval failed, so that the model had the traceback alone, or in `c1` and `c2` the traceback and the pins. Calls of `off`, `b1` and `b2` do not count. |

These fields say what the retrieved context was. Files written before them lack them:

- Call `pinned` (`b1`, `b2`, `c1` and `c2` only): `[path, start_line, end_line]` for
  each pin of the arm, with `path` relative to the checkout, in the order of the prompt. It is
  empty if there was nothing to pin. A pin that did not fit in the allowance for pins
  is listed here, but not in `context`.
- Call `context` (RAG-on calls only): the pins and retrieved chunks whose text was in the
  generator's prompt, in the order of the prompt, each with `path` (relative to
  the checkout), `start_line`, `end_line` and `text`. `text` is what the prompt
  carried. Pins are cut at their own allowance and retrieved chunks at the prompt
  budget (see "The arms" in METHODOLOGY.md), so there can be a cut in each part. The
  text of a chunk that was cut ends with the package's `...(truncated)...`. A chunk
  that did not fit is not listed. Without pins, the list is empty if retrieval failed
  or returned nothing. In `b1` and `b2` it has pins alone.
- Judgment `source_added`: `[path, start_line, end_line]` for each chunk that the
  judge's source for this comparison has besides the fixed segments, or `[]`. Like
  `overlap`, a skipped pair has it too, though the judge was not asked.

Like `evals/run.py`, it exits with status 1 if there were judge failures, once
the results file is written.

The printed summary has the same counts, after a line per fixture with how many
frames were mapped and how many recorded lines have drifted. It is laid out like
the synthetic one (see [Reading the summary](#reading-the-summary)).

With other arms than `off,a`, the summary names the arms instead of RAG-on and
RAG-off, and has these parts:

- `By arm`: a line for each arm with its calls, generation failures, retrieval
  failures (not for `off`, `b1` and `b2`), median latency, and mean prompt and completion tokens.
  The means are over the calls that reported token usage.
- One summary per comparison, under `== Arm c1 against arm a, the baseline ==`. The
  baseline's calls, tokens and cost are in each of them, so do not add them up.
- The wall-clock time of the whole run, once.

If there are several comparisons and any of them has judge failures, a
`JUDGE FAILURES` line for all of them together comes before the first summary.

These numbers are provisional, because the judge is not calibrated yet, and are
reported apart from the synthetic set's. What the judge is shown, what the two
groups mean, how the replay works and its limits are in "Real-world fixtures" in
METHODOLOGY.md.

**In CI:** Actions tab > Real-world evals > Run workflow
(`.github/workflows/real-world-evals.yml`, manual only). It takes the same secrets
and variables as the `Evals` workflow (see [Running in CI](#running-in-ci)) and
these inputs:

| Input | Default | Harness flag |
|---|---|---|
| `runs` | `3` | `--runs` |
| `arms` | empty (the harness default, `off,a`) | `--arms`, passed only when set. Must be names separated by commas, without spaces. |
| `fixture` | empty (all fixtures) | `--fixture`, passed only when set. One fixture name. |
| `seed` | empty (unseeded) | `--seed`, passed only when set. Must be an integer. |
| `judge_concurrency` | empty (the harness default, 8) | `--judge-concurrency`, passed only when set. Must be a positive integer. |
| `generator_model` | empty (default `gpt-6-luna`) | `OPENAI_MODEL` env var. |
| `rejudge_run_id` | empty (a new run) | `--rejudge`, on the results file of that run of this workflow. The number in the run page's URL. `runs`, `arms`, `fixture` and `generator_model` are ignored then. |
| `rejudge_all` | `false` | `--rejudge-all`. Needs `rejudge_run_id`. |

The summary is on the run page, and the results file is in the
`real-world-eval-results` artifact, kept 90 days. A run with judge failures ends
as a failed job, with the count above the summary and in an error annotation. Its
results file is uploaded all the same, so its run ID can be given as
`rejudge_run_id`. With no fixtures, or nothing to judge again, the run succeeds
and there is no artifact.

### Judging a saved file again

```bash
export EVAL_JUDGE_API_KEY=...
export EVAL_JUDGE_BASE_URL=https://openrouter.ai/api/v1
export EVAL_JUDGE_MODEL=anthropic/claude-...
python evals/real_world/run.py --rejudge evals/results/real-world-20261225T044757Z.json
```

This judges the explanations that are already in a results file, for example
after a run that lost comparisons to judge failures. It explains nothing and
builds no index, so it needs neither `OPENAI_API_KEY` nor the `[rag]` extra, and
only the judge is paid for.

- By default it judges the pairs whose judgment is a judge failure, and the pairs
  that have none because the file was made with `--no-judge`. Every other judgment
  is kept as it is.
- With `--rejudge-all` it judges every pair that has two explanations.
- A pair keeps its recorded A/B position. Only a pair that has none draws one,
  from `--seed`.
- The judge is shown what it would be in a run that made this file: the fixture's
  fixed segments and the `context` saved with the pair's calls. Nothing is
  retrieved again.
- The arms are those of the file. Each comparison is judged by the rules above, on
  its own pairs. A file without `arm` on its calls has the arms `off` and `a`, and
  one comparison. The judgments it has are kept without `candidate` and `baseline`,
  and new ones have them.
- If the RAG-on calls have no `context`, because the file is from before it was
  recorded, the judge is shown the fixed segments alone, and a line of the output
  says so. If even one lacks it, that goes for every pair, so that one file never
  mixes the two.
- `--runs`, `--arms`, `--fixture`, `--no-judge` and `--allow-index-cost` cannot be
  used with it.

It stops before anything is paid for if the new judgments would not be comparable
with the ones in the file:

- a fixture is gone, or is at another commit than the one it was explained at;
- a fixture's fixed segments, which are built again from that commit, do not have
  the `sha256` in the file's `judge_sources`;
- `EVAL_JUDGE_MODEL` is not the file's `judge_model`. With `--rejudge-all` it may
  be another model, which is then recorded.

It does not notice a change to the judge prompt or to a fixture's expected cause.
Compare the two git SHAs in the new file if that matters.

The result is a new `real-world-<timestamp>.json`. The file it started from is
never changed, and if there is no pair to judge no file is written. What the
generator produced is carried over (`calls`, `fixtures`, `git_sha`,
`generator_model`, `embedding_model` and `runs`), and so are `judge_sources` and
`seed` if the file has them. The tallies are counted again over all judgments.
`timing` is that of the judging, except `generator_seconds`, which is carried over
from the file, or is 0 if the file has none. New fields:

- Each new judgment has `rejudged: true`.
- `rejudged_from`: the `file` it started from and that file's `timestamp`; the
  `git_sha` of the code that judged again; the `mode`, `failures` or `all`; and
  `rejudged`, how many pairs the judge was asked about.

A new judgment keeps the `overlap` recorded for its pair. Where there is none, it
is worked out from the recorded retrieval. The paths in there are those of the
machine that explained the fixture, so they are matched from the checkout's
directory on, whose name has the commit in it. If a path cannot be matched, the
overlap is `unknown`.

## Reading the summary

If the first line starts with `JUDGE FAILURES`, that many comparisons have no
verdict and the run is incomplete, whatever the counts below it say. The process
also exits with status 1.

Read the win counts **per group**, not just the aggregate. The aggregate
hides which class of error RAG actually helps with. Fixtures split into two
groups by where the cause lives:

- **Group A** (10 fixtures): the cause lives in the app's own source (a
  bad queryset lookup, a missing null check, a broken model method),
  something the RAG index can retrieve and RAG-off cannot see at all.
- **Group B** (5 fixtures): the traceback itself already names the cause
  (a typo'd template name, a missing tag library, a bad import), with no
  extra source context needed to identify it.

See the Results section below for what three runs actually show: RAG-on won
convincingly in both groups. Group B was designed as a RAG-neutral control; the data says it isn't
one.

Below the win counts:

- **Wall-clock time by phase**: seconds spent in the generator phase
  (always sequential) and in the judge phase, with the
  `--judge-concurrency` value used and the total retry count across all
  judge calls. A nonzero retry count means the judge provider rate limited,
  timed out, failed, or returned an empty reply; if rate limits or timeouts
  make it high, lower `--judge-concurrency`. This is run
  duration, not the per-call latency reported below.
- **In-flight budget retries**, only when there were any: how many of those
  retries waited for credit held by other judge requests. It is printed near the
  top. Lower `--judge-concurrency` to avoid them.

- **Per-question yes counts**, split by group: how often each side
  correctly identified the cause, pointed at the fix location, proposed a
  working fix, avoided fabrication, and was written for a learner. Useful for diagnosing *why*
  a side won or lost, not just that it did.
- **Latency**: mean and p50, RAG-off vs RAG-on. This is not a side note.
  `process_exception` blocks the request path today, so p50 here is what
  every real 500 already waits on. It's also load-bearing for the
  `debug page injection` roadmap item's decision rule
  (see `docs/roadmap.md`).
- **Token usage and estimated cost**, printed as separate Generator and
  Judge lines (plus a combined total) so the split between them is
  visible (the judge is usually the larger of the two, see "What it
  costs" above). Each side is only reported when the corresponding API
  response carried usage data (it always does against the real OpenAI and
  OpenRouter APIs; a local OpenAI-compatible server via `OPENAI_BASE_URL`
  or `EVAL_JUDGE_BASE_URL` may not return `usage`, in which case that line
  prints "not captured"). The cost estimate uses a small hardcoded price
  table in `evals/run.py` (`PRICING_PER_1K_TOKENS`) that will drift out of
  date, so treat it as a rough order of magnitude, not a bill. A model
  (generator or judge) with no entry in that table prints its token counts
  with "no pricing entry for this model" instead of a dollar figure.

- **Split by overlap**: raw counts of wins and of `no_fabrication` and
  `points_to_fix_location` yes answers per group, split by whether RAG-on's
  returned chunks overlap the judge's source (see "Results split by
  overlap"). Printed after the claim counts, labelled provisional, and only
  on a complete run.

The results JSON carries the same information for later comparison:
`timing` (`generator_seconds`, `judge_seconds`, `judge_concurrency`),
`judge_retries_total` (sum of per-judgment `retries`), and `seed` (the
`--seed` value, or `null`).

A run where more than a third of judge comparisons were judge failures doesn't
print win tallies, per-question yes counts, or claim counts at all. Those
numbers on a mostly-failed sample look like a finding when they're really
noise. Instead the summary prints the failure count, the most common judge
error, and a line stating the run is incomplete. Latency and token usage
still print either way, since those reflect calls actually made, not
judgments actually reached.

A judge response that has content but doesn't parse (see
`evals/judge.py:parse_judge_response`) is not retried. It is recorded as a
judge failure, as is a comparison that exhausts its retries. Judge failures
are counted separately and excluded from the win counts and per-question
tallies. They are never silently dropped and never counted as ties.

A judgment that is a judge failure, in the synthetic and the real-world results
file, has `raw_reply`. If the reply did not parse, or had an empty claims list
for an explanation with specific claims, it is the first 4,000 characters of that
reply (`RAW_REPLY_MAX_CHARS`), so the place that an error names can be past the
cut. It is `null` if there was no reply to use: an API error, an empty reply, or
a reply that hit the output cap with no content. A successful judgment does not
have the field, and neither does a skipped pair. Files written before it lack it.

### Judge sources

New top-level field in the results JSON (additive; results files written
before it existed lack it, and nothing in the harness requires it):

- `judge_sources`: maps each fixture name that was run to
  `{"sha256": <hex sha256 of the UTF-8 text>, "text": <text>}`, where `text`
  is exactly the "Relevant project source" section passed to the judge for
  that fixture (the same text for both sides of every comparison). It lets a
  score change be checked against a change in the judge's evidence.

### Retrieval and overlap fields

All additive. Results files written before them lack the fields and load as
overlap "unknown", without error.

- Call `retrieval` (RAG-on calls only): `{"top_k": <int>, "candidates":
  [...]}`, or `null` when the retriever logged nothing for that call. One
  candidate per row of the retriever's pool (20 rows, or `top_k` if larger),
  in distance order, each with `file_path`, `start_line`, `end_line`, `rank`
  (1-based, before the `top_k` cut), `survived_cut` and `returned` (survived
  the cut and was not dropped by per-file dedup). No chunk text.
- Judgment `overlap`: `"overlap"`, `"no_overlap"` or `"unknown"`.
- `judge_sources[*].spans`: `[path, start_line, end_line]` for every segment
  of that fixture's judge source.
- Top-level `overlap_split`: the same raw counts the summary prints.

### Generation failures

A call whose explanation is `null`, empty, or whitespace-only is a generation
failure, not an explanation. It is never sent to the judge, so a broken
generator cannot show up as a run of ties.

New fields in the results JSON (additive; results files written before they
existed still load, and readers treat a call without `generation_failed` as
failed when its explanation is blank):

- Each entry in `calls`:
  - `generation_failed`: `true` when the explanation was missing or blank.
  - `generation_error`: the reason from the middleware's stdout line
    `Failed to get an explanation from the model API: <reason>` (first line
    only), or `null` if the line was not printed. The line is still shown on
    the console.
- Each entry in `judgments` for a pair where either call failed:
  - `judgment_skipped: true`, `judge_failure: false`.
  - `generation_failed_sides`: `["rag_on"]`, `["rag_off"]`, or both.
  - Only `fixture`, `group`, `run_index`, `rag_on_is_a`, `retries` (0) and
    `in_flight_retries` (0) are set; there are no `winner_side`, `a`, or `b`
    fields.

Skipped pairs count toward no group's wins, ties, per-question counts, or
claim counts, and are left out of the judge-failure ratio.
If every pair was skipped, the summary prints `RUN INCOMPLETE` instead of win tallies.

The summary prints two lines (and the `evals.yml` job summary carries the same):

- `Generation failures: X of N calls`
- `Skipped pairs (generation failure, not judged): S`

When X is above zero, the `evals.yml` job also emits a `::warning::`
annotation with the count. The run still succeeds.

## Results

Final numbers, from the 2026-09-20 run (`evals/results/20260920T204005Z.json`):
3 runs across all 15 fixtures, 45 comparisons, 2 judge failures, 43 scored.
These numbers predate the `str_recursion` source-extraction fix and were
not re-run.

**Pre-audit results.** Every number in this section, and the TL;DR above,
was measured before the fixture leakage audit. At that time the fixture app
contained comments that stated the fix for `bad_lookup` and `str_recursion`
and described the seed data behind `missing_profile`, `non_unique_get` and
`none_attribute`, and RAG-on could retrieve them. The RAG-on win rate here is
therefore possibly inflated and is not comparable with runs made
after the audit. Re-run to get a clean baseline. See "Fixture authoring
rules" in METHODOLOGY.md.

**RAG-on won 35 of 43 scored comparisons** (5 rag-off, 3 tie).

`identifies_cause` and `written_for_learner` aren't shown below, since both
sides answer those correctly almost every time and they don't
discriminate. `points_to_fix_location`, `no_fabrication`, and
`fix_would_work` do.

Group A: 30 comparisons, Group B: 15. 2 judge failures excluded; the per-group split was not recorded.

| Question | Group | RAG-on yes | RAG-off yes |
|---|---|---|---|
| `points_to_fix_location` | A | 26 | 13 |
| `points_to_fix_location` | B | 11 | 7 |
| `no_fabrication` | A | 26 | 17 |
| `no_fabrication` | B | 14 | 5 |
| `fix_would_work` | A | 28 | 22 |
| `fix_would_work` | B | 14 | 12 |

Claims checked per side: 109 (RAG-on) vs 104 (RAG-off) in group A, 56 vs
57 in group B. Both sides state plenty of checkable specifics, and the
judge isn't defaulting to an empty claims list on either side.

Latency: p50 2.12s RAG-off, 2.22s RAG-on. RAG adds no meaningful overhead
on top of the generator call itself.

The table above is the `gpt-4o-mini` run (Evals #9). It predates the change of
default generator to `gpt-6-luna`, and the overlap split below was measured on
`gpt-6-luna`, so the two are not directly comparable.

Methodology history and fixed harness bugs: see METHODOLOGY.md.

### Current baseline (provisional)

**Provisional until `judge-calibration-set` passes. No decision rule is applied
to it.**

From the 2026-12-24 Evals workflow run 51492064990 (results file
`20261224T023817Z.json`, commit cb14906): generator `gpt-6-luna`, judge
`anthropic/claude-sonnet-5`, `--runs 3`, seed 42. 90 generator calls with 0
generation failures. 45 comparisons, 44 scored, 1 judge failure, 0 unknown
overlap. This is the first run after the `import_typo` fixture was reduced to a
single bug.

| Group | Scored comparisons | RAG-on wins | RAG-off wins | Ties |
|---|---|---|---|---|
| A | 29 | 24 | 4 | 1 |
| B | 15 | 11 | 2 | 2 |
| **Total** | **44** | **35** | **6** | **3** |

| Question | Group | RAG-on yes | RAG-off yes |
|---|---|---|---|
| `points_to_fix_location` | A | 24 | 18 |
| `points_to_fix_location` | B | 11 | 13 |
| `no_fabrication` | A | 26 | 15 |
| `no_fabrication` | B | 14 | 9 |
| `fix_would_work` | A | 28 | 21 |
| `fix_would_work` | B | 15 | 14 |

Claims recorded per side: 155 (RAG-on) vs 143 (RAG-off) in group A, 78 vs 72 in
group B.

Latency: p50 2.28s RAG-off, 2.61s RAG-on.

Estimated cost for the pass: about $1.63, of which about $1.62 is the judge.

Judge failure: `bad_lookup`, run index 2. The judge returned no content and was
not retried.

## Results split by overlap

**Provisional until `judge-calibration-set` passes: the judge is not yet
calibrated.**

The judge checks claims against a fixed set of source segments: the failing
function (plus same-class methods it reaches via `self.`), the `urls.py`
route, any templates the fixture names, and, for settings fixtures, the one
named setting. A comparison is tagged **overlap** when a chunk RAG-on
actually returned (`returned` is true, so after the `top_k` cut and per-file
dedup) shares a file with one of those segments and has an intersecting
line range (inclusive, so a shared boundary line counts). Otherwise it is
**no_overlap**. A comparison with no retrieval record, or from a results
file written before this split existed, is **unknown** and is left out of
every cell; the unknown count is printed separately.

The tag is computed from the same segments the judge was shown (the
segments carry file and line spans; the judge text is unchanged), by
`tag_overlap` in `evals/run.py`. Counts are raw, not rates, because the
cells are small (a group has 15 or fewer comparisons per run).

How to read it: if RAG-on still wins `no_fabrication` on no-overlap
comparisons, shared source is not what drives its advantage. If the
advantage disappears there, the headline in this file has to be restated.

Results, from the 2026-12-24 Evals workflow run 51492064990 (results file
`20261224T023817Z.json`, commit cb14906): generator `gpt-6-luna`, judge
`anthropic/claude-sonnet-5`, `--runs 3`, seed 42. 44 of 45 comparisons were
scored, with 0 generation failures, 1 judge failure, and 0 unknown overlap.
Raw counts. The `no_fabrication` and `points_to_fix_location` columns are
yes counts, RAG-on / RAG-off.

| Group | Overlap | Comparisons | Wins RAG-on / RAG-off / tie | `no_fabrication` | `points_to_fix_location` |
|---|---|---|---|---|---|
| A | overlap | 23 | 22 / 0 / 1 | 23 / 12 | 20 / 16 |
| A | no overlap | 6 | 2 / 4 / 0 | 3 / 3 | 4 / 2 |
| B | overlap | 15 | 11 / 2 / 2 | 14 / 9 | 11 / 13 |
| B | no overlap | 0 | 0 / 0 / 0 | 0 / 0 | 0 / 0 |

Reading it, without going further than the counts allow:

- 38 of 44 scored comparisons are overlap, so the no-overlap cell is still too
  small to answer the question this split was built for.
- The 6 no-overlap comparisons are three runs each of `non_unique_get` (RAG-off
  won all three) and `missing_post_key` (RAG-on 2, RAG-off 1).
- In those 6, RAG-off won 4 and RAG-on 2, and `no_fabrication` is level at 3 and
  3. Six comparisons from two fixtures support no conclusion in either
  direction.
- In Group B, RAG-on leads on `no_fabrication` (14 vs 9) and trails on
  `points_to_fix_location` (11 vs 13), and every Group B comparison is overlap.
- New fixtures are still needed to fill the no-overlap cell.

This run is provisional for the reason at the top of this section.

## Fix validity

Two runs of the Fix validity workflow, 51689372878 (run 1) and 51691420213
(run 2), both at commit b669e8f. Both reuse the explanations of Evals run
51492064990 (results file `20261224T023817Z.json`), with patch writer
`gpt-6-luna` and the same prompts. Each made 225 patch-writer calls, with 0
patch-writer failures, 0 retries and 0 patches blocked by redaction. What each
number can and cannot show is in "Fix-validity pipeline" in METHODOLOGY.md.

Every cell with two numbers is run 1 / run 2. Raw counts.

Every row has 45 explanations. "Explained" is the judge's `identifies_cause`,
so it is provisional: 44 with 1 unknown in every RAG row in both runs. It does
not apply to the control arm.

| Arm and mode | Fix proposed | Patch applied | Does not parse | Verified | Verified, group A (of 30) | Verified, group B (of 15) |
|---|---|---|---|---|---|---|
| `rag_on adapted` | 43 / 43 | 43 / 43 | 0 / 0 | 43 / 43 | 28 / 28 | 15 / 15 |
| `rag_on literal` | 45 / 45 | 45 / 45 | 1 / 1 | 40 / 41 | 25 / 26 | 15 / 15 |
| `rag_off adapted` | 41 / 43 | 41 / 43 | 0 / 0 | 39 / 42 | 25 / 28 | 14 / 14 |
| `rag_off literal` | 43 / 45 | 43 / 45 | 0 / 0 | 25 / 22 | 15 / 13 | 10 / 9 |
| `control` | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 | 0 / 0 |

### Verified of 3, per fixture

The control arm verified 0 of 3 for every fixture in both runs. A weak oracle
also passes a fix that swallows the exception and returns some text.

| Fixture | `rag_on adapted` | `rag_on literal` | `rag_off adapted` | `rag_off literal` |
|---|---|---|---|---|
| `none_attribute` (weak oracle) | 3 / 3 | 3 / 3 | 2 / 3 | 0 / 0 |
| `str_recursion` | 3 / 3 | 3 / 3 | 3 / 3 | 0 / 0 |
| `bad_lookup` | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| `missing_profile` (weak oracle) | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| `non_unique_get` | 3 / 3 | 2 / 3 | 2 / 2 | 2 / 1 |
| `unexpected_kwarg` | 3 / 3 | 2 / 2 | 3 / 3 | 0 / 0 |
| `unvalidated_int` | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| `missing_fk` | 3 / 3 | 3 / 3 | 3 / 3 | 0 / 0 |
| `missing_post_key` (weak oracle) | 1 / 1 | 0 / 0 | 0 / 2 | 1 / 0 |
| `get_not_404` | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| `template_typo` | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| `url_name_typo` | 3 / 3 | 3 / 3 | 3 / 3 | 2 / 1 |
| `missing_tag_library` | 3 / 3 | 3 / 3 | 3 / 3 | 3 / 3 |
| `import_typo` | 3 / 3 | 3 / 3 | 2 / 2 | 0 / 0 |
| `unclosed_tag` | 3 / 3 | 3 / 3 | 3 / 3 | 2 / 2 |

### Judge versus oracle

The judge's `fix_would_work` against the oracle, for the explanations with an
applied patch and an answer from the judge. The rest are left out. The judge
side is provisional.

| Arm and mode | "Would work", verified | "Would work", not verified | "Would not", verified | "Would not", not verified | Left out |
|---|---|---|---|---|---|
| `rag_on adapted` | 42 / 42 | 0 / 0 | 0 / 0 | 0 / 0 | 3 / 3 |
| `rag_on literal` | 39 / 40 | 4 / 3 | 0 / 0 | 1 / 1 | 1 / 1 |
| `rag_off adapted` | 31 / 33 | 1 / 1 | 7 / 8 | 1 / 0 | 5 / 3 |
| `rag_off literal` | 24 / 21 | 10 / 14 | 0 / 0 | 8 / 9 | 3 / 1 |

Verdicts that changed between the two runs, of 45 per row: `rag_on adapted` 0,
`rag_on literal` 1, `rag_off adapted` 3, `rag_off literal` 3.

### Reading it

- As written (literal), RAG-on verified 40 and 41 of 45 and RAG-off 25 and 22.
- Adapted, RAG-on verified 43 and 43 and RAG-off 39 and 42. That difference is
  within the variation between the two runs and supports no conclusion.
- The control arm proposed no fix in either run.
- Five fixtures verified 0 of 3 for RAG-off as written in both runs:
  `none_attribute`, `str_recursion`, `unexpected_kwarg`, `missing_fk`,
  `import_typo`.
- `missing_post_key` verified at most 2 of 3 in every row.
- When the judge said a fix would not work, the literal patch was not verified
  in every case (9 of 9, then 10 of 10). When it said a fix would work, the
  literal patch was not verified 4 and 3 times of 43 for RAG-on, and 10 of 34
  then 14 of 35 for RAG-off. The judge side of this comparison is provisional,
  and a literal failure can come from applying an illustrative snippet word for
  word.
- Limits: 15 synthetic fixtures; both runs reuse one set of explanations, so
  the variation measured is the patch writer's only; one patch-writer model;
  literal mode is a strict lower bound; three weak oracles.

## Limitations

See "Results split by overlap" for the measurement of this. The judge is shown the failing function's own source
(`_build_judge_source` in `evals/run.py`), the same source RAG-on's
retriever draws from. For a fixture whose fix location is a setting
(for example `fixture_app/settings.py:INSTALLED_APPS`), the judge also sees
that one named setting, extracted alone and never the whole file. So part
of RAG-on's `no_fabrication` advantage is judge and generator overlapping on material RAG-off never sees, not
necessarily RAG-on being more careful. And claim statuses are
spot-checked, not exhaustively audited: `evals/spotcheck.py` (see below)
flagged 14 of 363 claims on the 2026-09-17 run and all 14 held up on
manual inspection. That is a sample that didn't turn up a false positive,
not a proof that none exists.

From the earlier `evals/results/20260916T235351Z.json` run: the judge's
own reasoning showed RAG-on anchoring on an adjacent retrieved chunk for
`missing_post_key`, redirecting the fix to a retrieved template instead
of the view. Retrieval reduces fabrication; it does not eliminate it, and
a wrong chunk ranking high introduces its own kind of error. Whether that
recurs across more fixtures is exactly what the roadmap's "Retrieval
anchoring" item would test (see `docs/roadmap.md`).

## Real-world set (provisional)

**Provisional until `judge-calibration-set` passes: the judge is not calibrated.
No decision rule is applied to these results.** The fixtures are drawn from
public projects (see "Real-world fixtures" in METHODOLOGY.md). Their results are
separate from the synthetic set's above: do not add or compare the two.

### The run

| | |
|---|---|
| Date | 2026-12-27 |
| Workflow | Real-world evals (`real-world-evals.yml`), run 52121935166 |
| Results file | `real-world-20261227T144718Z.json` |
| Commit | 97331d4 (`main`) |
| Generator | `gpt-6-luna` |
| Embedding model | `text-embedding-3-small` |
| Judge | `anthropic/claude-sonnet-5` |
| `runs` / seed | 3 / 42 |
| Fixtures / generator calls | 14 / 84 |

To reproduce it, run the workflow on that commit with `runs` 3 and `seed` 42, or
locally, with the environment variables under "Replaying real-world fixtures":

```bash
git checkout 97331d4
python evals/real_world/run.py --runs 3 --seed 42
```

A new run will not give the same counts, because generator and judge outputs
are not deterministic.

There were 2 generation failures, both RAG-on and both an empty reply at the
1,000-token limit (`nautobot-8025` run index 1, `wagtail-9561` run index 2), and
0 retrieval failures. Of 42 comparisons, 40 were scored and 2 skipped, with 0
judge failures.

This run was judged on the fixed source alone, without the retrieved context that
the judge is shown now, so its results are not comparable with those of later runs.

### Wins

| Group | Scored comparisons | RAG-on wins | RAG-off wins | Ties |
|---|---|---|---|---|
| `fix_outside_traceback` | 12 | 10 | 1 | 1 |
| `fix_in_traceback` | 28 | 15 | 10 | 3 |
| **Overall** | **40** | **25** | **11** | **4** |

### Wins split by overlap

| Group | Overlap | Comparisons | RAG-on wins | RAG-off wins | Ties |
|---|---|---|---|---|---|
| `fix_in_traceback` | overlap | 9 | 7 | 2 | 0 |
| `fix_in_traceback` | no overlap | 19 | 8 | 8 | 3 |
| `fix_outside_traceback` | overlap | 6 | 6 | 0 | 0 |
| `fix_outside_traceback` | no overlap | 6 | 4 | 1 | 1 |

### Yes answers per question

Out of 40 scored comparisons.

| Question | RAG-on yes | RAG-off yes |
|---|---|---|
| `identifies_cause` | 30 | 30 |
| `points_to_fix_location` | 10 | 7 |
| `fix_would_work` | 34 | 30 |
| `written_for_learner` | 40 | 40 |
| `no_fabrication` | 28 | 24 |

### Retrieval

Over the 42 RAG-on calls, how often a file named in the fixture's
`expected_fix_locations` was:

| Where | Calls |
|---|---|
| among the recorded candidates | 24 |
| among the returned chunks | 9 |

As an observation: the file with the fix was often found by the search and then
not returned to the model. These are file-level counts, and they do not show why.

To see where each expected fix location landed in a saved results file, run:

```bash
python evals/real_world/fix_locations.py PATH
```

It reports, for every RAG-on call and expected fix location, one of the states
below, as totals at chunk level and at file level, and by fixture and location at
chunk level. It calls no API and costs nothing, and on first use it fetches the
fixtures' source. "Retrieved" means a matching chunk was returned to the model.
"Dropped by dedup" means none was returned, but one made the `top_k` cut and was
then dropped by the one-chunk-per-file dedup. "Ranking miss" means a matching
chunk was among the recorded candidates, and all of them ranked below the cut.
"Recall miss" means no recorded candidate matched. A call whose retrieval was not
recorded, or whose paths cannot be matched to the source, counts as "no record".

Each arm with RAG has a report of its own, under a heading with its name. For `c1`
and `c2` there is one more state, before the others: "pinned" means that a pin that
the prompt carried shares a file and a line with the location. Such a pin is in both
the call's `pinned` and its `context`. One that was cut counts with all its lines,
also those that were cut off. One that did not fit does not count, and the location
gets one of the other states. A call whose retrieval failed can be "pinned" too.
Retrieved chunks are counted whether or not the prompt budget had room for them:
"retrieved" is what the package's own record says. In `c1` and `c2`, a returned chunk
that overlaps with a pin is left out of the prompt and still counts, so for these
arms "retrieved" does not prove that the model saw it. The call's `context` does. A
file without arms has one report, without headings.

`b1` and `b2` do not retrieve, so their reports have two states only: "pinned", with
the meaning above, and "not pinned", for every other location. They have no best rank.

### Limits

- The judge is not calibrated.
- There are only 14 fixtures, each run 3 times, so comparisons of one fixture
  are not independent.
- Only 12 scored comparisons have the fix outside the traceback.
- The judge sometimes calls a name fabricated when it is not in the source it
  was shown. How often has not been measured.

### The runs of 2026-12-30

**Provisional until `judge-calibration-set` passes. No decision rule is applied to
these results.** Four runs: a re-baseline of arm `a` against RAG-off (`off`) under
the new judge source, a run of arms `c1` and `c2` against arm `a`, a second
judging of that run, and a second run of the same arms. The arms are under "The
arms" in METHODOLOGY.md.

| | Run 1, re-baseline | Run 2, arms |
|---|---|---|
| Date | 2026-12-30 | 2026-12-30 |
| Workflow | Real-world evals, run 52653411258 | Real-world evals, run 52658541296 |
| Results file | `real-world-20261230T014516Z.json` | `real-world-20261230T022607Z.json` |
| Commit | 9845351 | 9845351 |
| Arms | `off,a` | `a,c1,c2` |
| Generator | `gpt-6-luna` | `gpt-6-luna` |
| Judge | `claude-sonnet-5` | `claude-sonnet-5` |
| Judge concurrency | 2 | 2 |
| `runs` / seed | 3 / 42 | 3 / 42 |
| Fixtures / generator calls | 14 / 84 | 14 / 126 |

The judge is the same model as in the run of 2026-12-27, reached by another
route: through the Anthropic API here, and as `anthropic/claude-sonnet-5`
through OpenRouter before. In all four runs the judge was shown the shared source,
with the retrieved context (see "Judging a replay" in METHODOLOGY.md).

To reproduce runs 1 and 2, run the workflow on that commit with `runs` 3, `seed` 42,
`judge_concurrency` 2 and the `arms` above, or locally, with the environment
variables under "Replaying real-world fixtures":

```bash
git checkout 9845351
python evals/real_world/run.py --runs 3 --seed 42 --judge-concurrency 2 --arms off,a
python evals/real_world/run.py --runs 3 --seed 42 --judge-concurrency 2 --arms a,c1,c2
```

A new run will not give the same counts.

Read the numbers below with these in mind:

- In runs 1 to 4, `c1` and `c2` were each judged against `a`, not against each
  other. Run 5 (below) judges `c2` against `c1`.
- Arm `a`'s explanations were generated again in run 2, so its numbers there
  differ from run 1.
- The same arm `a` explanations were scored `identifies_cause` 30 times in the
  `c1` comparison and 25 times in the `c2` comparison. The judge is not fully
  stable across comparisons, which `judge-calibration-set` is meant to measure.
- Against the run of 2026-12-27, run 1 changed both the judge's source and the
  generated explanations, so the two are not a before and after.
- Pins had no label and their own allowance of 6,000 characters.

#### Run 1: arm `a` against `off` (provisional)

There was 1 generation failure (arm `a`, `nautobot-8025` run index 0) and 0
retrieval failures. Of 42 comparisons, 41 were judged and 1 skipped, with 0 judge
failures and 0 retries.

| Group | `a` wins | `off` wins | Ties |
|---|---|---|---|
| `fix_in_traceback` | 19 | 5 | 5 |
| `fix_outside_traceback` | 5 | 2 | 5 |
| **Overall** | **24** | **7** | **10** |

Yes answers, out of 41 judged comparisons:

| Question | `a` yes | `off` yes |
|---|---|---|
| `identifies_cause` | 27 | 26 |
| `points_to_fix_location` | 14 | 9 |
| `fix_would_work` | 29 | 29 |
| `written_for_learner` | 41 | 41 |
| `no_fabrication` | 27 | 24 |

Claims: 241 for `a`, 222 for `off`.

| Generator | `off` | `a` |
|---|---|---|
| Median latency | 4.13 s | 4.57 s |
| Mean prompt tokens | 744 | 1,363 |
| Mean completion tokens | 351 | 491 |

The judge used 180,592 prompt and 232,960 completion tokens, $2.69 at $2 and $10
per million, in 1,181 seconds.

#### Run 2: arms `c1` and `c2` against `a` (provisional)

There was 1 generation failure (arm `a`, `netbox-21045`) and 0 retrieval
failures. In each comparison, 41 of 42 pairs were judged and 1 skipped, with 0
judge failures and 0 retries.

| Comparison | Group | Arm wins | `a` wins | Ties |
|---|---|---|---|---|
| `c1` against `a` | `fix_in_traceback` | 21 | 5 | 3 |
| `c1` against `a` | `fix_outside_traceback` | 5 | 4 | 3 |
| `c1` against `a` | **Overall** | **26** | **9** | **6** |
| `c2` against `a` | `fix_in_traceback` | 16 | 5 | 8 |
| `c2` against `a` | `fix_outside_traceback` | 4 | 2 | 6 |
| `c2` against `a` | **Overall** | **20** | **7** | **14** |

Yes answers, out of 41 judged comparisons:

| Question | `c1` yes | `a` yes, against `c1` | `c2` yes | `a` yes, against `c2` |
|---|---|---|---|---|
| `identifies_cause` | 34 | 30 | 32 | 25 |
| `points_to_fix_location` | 14 | 6 | 14 | 8 |
| `fix_would_work` | 35 | 29 | 37 | 28 |
| `written_for_learner` | 41 | 41 | 41 | 40 |
| `no_fabrication` | 36 | 30 | 33 | 28 |

Claims: 241 for `c1` and 252 for `a` against it; 240 for `c2` and 246 for `a`
against it.

| Arm | Median latency | Mean prompt tokens | Mean completion tokens | Mean pins | Mean source characters in the prompt |
|---|---|---|---|---|---|
| `a` | 5.35 s | 1,363 | 485 | 0 | 2,334 |
| `c1` | 4.69 s | 1,658 | 423 | 1 | 3,535 |
| `c2` | 5.14 s | 2,370 | 461 | 5.9 | 6,135 |

Where the fix location landed, in calls at chunk level, from
`fix_locations.py`:

| State | `a` | `c1` | `c2` |
|---|---|---|---|
| pinned | 0 | 12 | 24 |
| retrieved | 3 | 3 | 3 |
| dropped by dedup | 3 | 0 | 0 |
| ranking miss | 15 | 9 | 3 |
| recall miss | 21 | 18 | 12 |

Wins by where the fix sits in the traceback, as arm wins, `a` wins, ties:

| Fix location is in | Fixtures | `c1` | `c2` |
|---|---|---|---|
| the innermost project frame | 4 | 8, 2, 2 | 7, 1, 4 |
| another project frame | 5 | 10, 3, 1 | 8, 3, 3 |
| no frame | 5 | 8, 4, 3 | 5, 3, 7 |

The judge used 407,086 prompt and 455,413 completion tokens, $5.37, in 2,284
seconds. The generator took 683 seconds.

Runs 3 and 4 were made on 2026-12-30, with the harness at 9845351, the generator
`gpt-6-luna`, the judge `claude-sonnet-5` through the Anthropic API, judge
concurrency 2 and the same 14 fixtures.

#### Run 3: run 2 judged again (provisional)

Real-world evals run 52675588117, `real-world-20261230T044147Z.json`. It judged
every pair of run 2 again (`rejudge_run_id` 52658541296 with `rejudge_all`): the
same explanations from run 2's 126 generator calls, in the same A/B positions,
with the same judge. Of 82 comparisons, 81 were judged, with 1 judge failure
(`linkding-1348` run index 1, `c1` against `a`: the reply was not valid JSON). In
each comparison 1 pair was skipped, as in run 2.

| Comparison | Group | Arm wins | `a` wins | Ties |
|---|---|---|---|---|
| `c1` against `a` | `fix_in_traceback` | 20 | 4 | 4 |
| `c1` against `a` | `fix_outside_traceback` | 5 | 4 | 3 |
| `c1` against `a` | **Overall** | **25** | **8** | **7** |
| `c2` against `a` | `fix_in_traceback` | 15 | 8 | 6 |
| `c2` against `a` | `fix_outside_traceback` | 6 | 3 | 3 |
| `c2` against `a` | **Overall** | **21** | **11** | **9** |

How often the judge repeated itself, over the 81 comparisons judged in both run 2
and run 3:

- The same verdict in 61 (75%). Cohen's kappa was 0.58.
- 4 verdicts changed from one side to the other, and 16 changed to or from a tie.
- The same verdict in 33 of 40 for `c1`, and in 28 of 41 for `c2`.

The same answer to each question, out of 162 (two explanations in each
comparison):

| Question | Same answer |
|---|---|
| `identifies_cause` | 150 |
| `points_to_fix_location` | 156 |
| `fix_would_work` | 148 |
| `written_for_learner` | 160 |
| `no_fabrication` | 137 |

A single verdict is not fully repeatable, mostly around ties, while the totals
moved little. This is the judge's agreement with itself, not with a human, and
does not stand in for `judge-calibration-set`.

The judge used 407,086 prompt and 463,046 completion tokens, $5.44, in 2,325
seconds.

#### Run 4: a second run of arms `c1` and `c2` against `a` (provisional)

Real-world evals run 52675649666, `real-world-20261230T043410Z.json`, arms
`a,c1,c2`, `runs` 3, seed 43. Of 126 generator calls, 3 failed (1 in arm `a`, 2
in arm `c2`). For `c1` against `a`, 41 of 42 pairs were judged and 1 skipped. For
`c2` against `a`, 38 of 42 were judged and 3 skipped, with 1 judge failure
(`linkding-1348` run index 2: the reply was not valid JSON).

| Comparison | Group | Arm wins | `a` wins | Ties |
|---|---|---|---|---|
| `c1` against `a` | `fix_in_traceback` | 15 | 9 | 5 |
| `c1` against `a` | `fix_outside_traceback` | 5 | 3 | 4 |
| `c1` against `a` | **Overall** | **20** | **12** | **9** |
| `c2` against `a` | `fix_in_traceback` | 16 | 4 | 6 |
| `c2` against `a` | `fix_outside_traceback` | 2 | 6 | 4 |
| `c2` against `a` | **Overall** | **18** | **10** | **10** |

Yes answers, out of 41 judged comparisons for `c1` and 38 for `c2`:

| Question | `c1` yes | `a` yes, against `c1` | `c2` yes | `a` yes, against `c2` |
|---|---|---|---|---|
| `identifies_cause` | 32 | 30 | 30 | 26 |
| `points_to_fix_location` | 12 | 11 | 12 | 11 |
| `fix_would_work` | 34 | 30 | 34 | 28 |
| `written_for_learner` | 41 | 41 | 38 | 38 |
| `no_fabrication` | 33 | 28 | 34 | 25 |

Mean prompt tokens were 1,363 for `a`, 1,658 for `c1` and 2,370 for `c2`, as in
run 2.

The judge used 395,079 prompt and 452,270 completion tokens, $5.31, in 2,310
seconds. The generator took 708 seconds.

Run 4's margins for both arms are smaller than run 2's.

To reproduce it, run the workflow on 9845351 with `runs` 3, `seed` 43,
`judge_concurrency` 2 and arms `a,c1,c2`. A new run will not give the same counts.

#### Runs 2 and 4 together (provisional)

The two runs are independent generations.

| Against arm `a` | Arm wins | `a` wins | Ties | Fixtures ahead, behind, level |
|---|---|---|---|---|
| `c1` | 46 | 21 | 15 | 9, 3, 2 |
| `c2` | 38 | 17 | 24 | 7, 1, 6 |

Over both runs, `c1` and `c2` did about equally against `a`. They were not judged
against each other in runs 1 to 4. Run 5 does it.

### The run of 2027-01-02

**Provisional until `judge-calibration-set` passes. No decision rule is applied to
these results.**

#### Run 5: arm `c2` against arm `c1` (provisional)

Real-world evals run 53332146896, `real-world-20270102T175528Z.json`, harness at
4001845, arms `c1,c2` (`c1` is the baseline), `runs` 3, seed 42, generator
`gpt-6-luna`, judge `claude-sonnet-5` through the Anthropic API, judge
concurrency 2, 14 fixtures. Of 84 generator calls there were 0 generation
failures and 0 retrieval failures. All 42 of 42 comparisons were judged, with 0
skipped, 0 judge failures and 0 retries.

| Comparison | Group | `c2` wins | `c1` wins | Ties |
|---|---|---|---|---|
| `c2` against `c1` | `fix_in_traceback` | 13 | 11 | 6 |
| `c2` against `c1` | `fix_outside_traceback` | 3 | 3 | 6 |
| `c2` against `c1` | **Overall** | **16** | **14** | **12** |

By fixture, `c2` was ahead in 4, behind in 7 and level in 3.

Yes answers, out of 42 judged comparisons:

| Question | `c2` yes | `c1` yes |
|---|---|---|
| `identifies_cause` | 37 | 32 |
| `points_to_fix_location` | 14 | 11 |
| `fix_would_work` | 37 | 31 |
| `written_for_learner` | 42 | 42 |
| `no_fabrication` | 32 | 35 |

Claims: 259 for `c2` and 249 for `c1`.

| Arm | Median latency | Mean prompt tokens | Mean completion tokens |
|---|---|---|---|
| `c1` | 4.82 s | 1,658 | 455 |
| `c2` | 4.57 s | 2,370 | 457 |

Wins by where the fix sits in the traceback, as `c2` wins, `c1` wins, ties:

| Fix location is in | Fixtures | `c2`, `c1`, ties |
|---|---|---|
| the innermost project frame | 4 | 3, 7, 2 |
| another project frame | 5 | 10, 3, 2 |
| no frame | 5 | 3, 4, 8 |

The judge used 224,526 prompt and 241,329 completion tokens, $2.86, in 1,199
seconds. The generator took 413 seconds.

Of the 30 comparisons with a winner, the explanation shown second (B) won 20 and
the one shown first (A) won 10. Positions are drawn at random, so this favors
neither arm, but it is something `judge-calibration-set` should check.

To reproduce it, run the workflow on 4001845 with `runs` 3, `seed` 42,
`judge_concurrency` 2 and arms `c1,c2`, or locally, with the environment variables
under "Replaying real-world fixtures":

```bash
git checkout 4001845
python evals/real_world/run.py --runs 3 --seed 42 --judge-concurrency 2 --arms c1,c2
```

A new run will not give the same counts.

## Spot-checking claim statuses

`evals/spotcheck.py` is not a verifier. Claims are English, and nothing
short of a human reading them settles whether one is right. What it does
is cheap and mechanical: it pulls every identifier, dotted filename, and
function-call-shaped token out of each claim's text and checks whether
that token literally appears in `evals/fixture_app/blog/`'s source. A
claim the judge marked "contradicted" that nonetheless names something
real in the source is exactly the failure mode worth a second look.
Either the judge is wrong, or it's right for a reason the naive token
match can't see. Run it against the latest results file with
`python evals/spotcheck.py`.

On the run of 2026-09-17, it flagged 14 of 363 claims, and all 14 were
correct judgments on manual inspection. The judge's "contradicted" calls
held up, and the spot-check just surfaced them for a human to confirm rather
than proving them wrong. Two examples worth naming: RAG-off asserted
`def post_preview(request):` when the real signature at `views.py:40` is
`def post_preview(request, post_id)`, and RAG-off said
`post_timeago.html` needs `{% load humanize %}` added when line 1 already
has it. Zero for zero on false positives in this run isn't a guarantee for
the next one. It's a script that flags candidates, not a correctness
proof.

## Files

- `fixture_app/`: a small, deliberately breakable Django blog. A
  standalone Django project (its own `settings.py`, `urls.py`, `manage.py`),
  not an installed package. `evals/run.py` points `DJANGO_SETTINGS_MODULE`
  at it directly.
- `fixtures.py`: the fixture registry, 15 records, each one URL that
  triggers one specific, realistic failure.
- `run.py`: the harness entry point described above.
  The fixture app sets `EXPLAIN_ERRORS_DEDUP = False` because one middleware instance serves every fixture and run, and dedup would replay cached explanations.
- `judge.py`: the judge prompt (`JUDGE_PROMPT_TEMPLATE`, easy to edit)
  and client.
- `spotcheck.py`: see "Spot-checking claim statuses" above.
- `fix_validity.py`: the two stages described in "Checking fix validity".
- `oracles.py`, `oracle_fixes.py`, `oracle_runner.py`: one pass condition per
  fixture, the hand-written fixes that test it, and the code that runs it on a
  patched copy of the fixture app. See METHODOLOGY.md.
- `real_world/`: see "Auditing real-world fixtures" and "Replaying real-world
  fixtures" above. Its `checkouts/`, which also holds the indexes, is git-ignored.
- `real_world/fix_locations.py`: where each expected fix location landed in
  retrieval; see "Real-world set (provisional)".
- `METHODOLOGY.md`: methodology history and fixed harness bugs.
- `results/`: git-ignored. One JSON file per run.
