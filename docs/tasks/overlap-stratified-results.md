# Task: overlap-stratified-results

## Goal

Turn the judge/retriever overlap limitation recorded in `evals/README.md` into a
measurement. The judge checks claims against the failing function's source and
related segments (`_build_judge_source` in `evals/run.py`). RAG-on often retrieves
the same material, so part of RAG-on's `no_fabrication` advantage may come from
judge and generator sharing source RAG-off never sees.

This task makes the harness record, for every RAG-on call, which chunks the
retriever considered and returned (file path, line range, rank), tags every
comparison as "overlap", "no_overlap" or "unknown", and reports raw counts split by
group and by overlap. It does not run the harness and records no numbers.

## Scope

### In

1. Package, `explain_errors/rag/retriever.py`:
   - `retrieve_chunks()` queries a candidate pool larger than `TOP_K`, applies the
     `TOP_K` cut itself, then the existing per-file dedup. The returned list must be
     exactly what it is today for the same index rows: the first `k` rows by
     distance, deduplicated by `file_path`, first occurrence kept.
   - The pool size is a module constant, `CANDIDATE_POOL_SIZE = 20`; the store is
     queried with `max(k, CANDIDATE_POOL_SIZE)`. Not a setting.
   - After the query, emit exactly one DEBUG record per retrieval on the module
     logger (`explain_errors.rag.retriever`, which propagates to the
     `explain_errors` logger), only when `logger.isEnabledFor(logging.DEBUG)`.
     Message: `"explain_errors: retrieval candidates top_k=%s candidates=%s"` with
     args `(k, len(candidates))`. Structured payload on the record via
     `extra={"explain_errors_retrieval": {"top_k": k, "candidates": [...]}}`.
   - Each candidate is a dict with exactly these keys, one per pool row, in pool
     order:
     - `file_path` (str, as stored in the index)
     - `start_line`, `end_line` (int)
     - `rank` (int, 1-based position by distance before the `TOP_K` cut)
     - `survived_cut` (bool, `rank <= top_k`)
     - `returned` (bool, true only for rows in the list `retrieve_chunks` returns,
       i.e. survived the cut and was not dropped by per-file dedup)
   - Never include `chunk_text`, `distance`, or any other source-derived text in the
     record or its message.
   - No record when RAG is disabled, the index is missing, or the query is never
     reached (index mismatch, embedding failure). No change to any WARNING or other
     log output, no new setting, no change to the prompt.
2. Harness, `evals/run.py`:
   - `_RetrievalCaptureHandler(logging.Handler)`, modelled on
     `_UsageCaptureHandler`: level DEBUG, keeps the `explain_errors_retrieval`
     payload of the last record that carries that attribute (`getattr(record,
     "explain_errors_retrieval", None)`), `None` until one arrives. Attached to the
     `explain_errors` logger in `_capture_call` next to the usage handler and removed
     in the same `finally`. No new `patch.object` and no other patch of package
     internals.
   - `_capture_call` adds `captured["retrieval"]`.
   - `run_fixture` adds `"retrieval"` to RAG-on call records only: the captured
     payload (`{"top_k": int, "candidates": [...]}`) or `None` when no record was
     emitted. RAG-off call records are unchanged.
   - Judge segments with line ranges: a `JudgeSegment` namedtuple
     `(label, content, spans)`, where `spans` is a tuple of
     `(path, start_line, end_line)` with `path` an absolute path string and lines
     1-based inclusive. A new `_judge_segments(fixture, exception)` does the work
     `_build_judge_source` does today; `_build_judge_source` becomes
     `[(s.label, s.content) for s in _judge_segments(fixture, exception)]`.
     Spans per segment:
     - failing function: the matched function's `lineno` to `end_lineno` in its
       file, plus one span per same-class method appended by
       `_function_source_and_lines`;
     - urls.py route: the matched `path()`/`re_path()` call's `lineno` to
       `end_lineno` in `blog/urls.py`;
     - each named template: line 1 to the file's last line;
     - named setting (settings-located fixtures): the assignment's `lineno` to
       `end_lineno` in that settings file.
     The span-returning helpers `_function_source_and_lines` and
     `_url_pattern_and_lines` replace the text-returning `_extract_function_source`
     and `_extract_url_pattern`, which have no remaining callers and are removed.
     `_extract_setting` and `_settings_source` keep their signatures and return
     values (tests use them), beside `_setting_and_lines`. Labels and content
     must be byte-identical to today's.
   - `build_judge_segments(fixtures, exceptions_by_fixture)` returns
     `{fixture_name: [JudgeSegment, ...]}`. `build_judge_sources` keeps its
     signature and output and is implemented on top of it. `main()` builds segments
     once and derives the source texts from them.
   - Overlap logic, pure functions:
     - `spans_intersect(a, b)`: true when both `(path, start, end)` spans name the
       same file (compare `os.path.normpath(os.path.realpath(path))`) and the
       inclusive line ranges intersect (`a.start <= b.end and b.start <= a.end`).
     - `comparison_overlap(retrieval, segments)`: `"unknown"` when `retrieval` is
       `None` or not a dict with a `candidates` list, or `segments` is `None`;
       `"overlap"` when any candidate with `returned` true intersects any span of
       any segment; otherwise `"no_overlap"`.
     - `tag_overlap(judgments, calls, segments_by_fixture)`: sets
       `judgment["overlap"]` on every judgment from the RAG-on call with the same
       `fixture` and `run_index`. A missing RAG-on call, a call without a
       `"retrieval"` key, or a fixture without segments gives `"unknown"`. Never
       raises on old-format data.
   - Tally: `tally_overlap_split(judgments)` returns
     ```
     {
       "by_group": {
         "A": {"overlap": CELL, "no_overlap": CELL},
         "B": {"overlap": CELL, "no_overlap": CELL},
       },
       "unknown": int,
     }
     CELL = {
       "comparisons": int,
       "wins": {"rag_on": int, "rag_off": int, "tie": int},
       "no_fabrication": {"rag_on": int, "rag_off": int},
       "points_to_fix_location": {"rag_on": int, "rag_off": int},
     }
     ```
     Skipped pairs and judge failures are excluded exactly as in
     `tally_judgments`. A scored judgment whose `overlap` is missing, `None`, or
     `"unknown"` counts only toward `unknown`. Yes counts map A/B to RAG-on/RAG-off
     through `rag_on_is_a`, as `tally_judgments` does. Raw counts only, no rates.
   - Results JSON (all additive): each `judge_sources[name]` entry gains
     `"spans"` (list of `[path, start_line, end_line]` across that fixture's
     segments; `sha256` and `text` unchanged); every judgment gains `"overlap"`;
     a new top-level `"overlap_split"` holds `tally_overlap_split(judgments)`.
   - `print_summary` prints the split in the same branch that prints win tallies
     (not on an incomplete run), after the claim counts, under a heading that says
     the split is provisional because the judge is not yet calibrated. For each
     group and each overlap value: comparisons, wins (RAG-on, RAG-off, tie), and
     `no_fabrication` and `points_to_fix_location` yes counts per side, followed by
     the unknown count. No percentages. `print_summary` keeps its signature and
     works on judgments with no `overlap` key (all unknown).
3. `evals/README.md`: section structure and method only (see Docs to update).

### Out

- Running `evals/run.py`, dispatching `evals.yml`, or any paid API call.
- Any result number in `evals/README.md`.
- Any change to the judge prompt, `evals/judge.py`, the text passed to the judge, or
  the A/B draw order.
- Ranking-miss / recall-miss reporting (retrieval-arms-eval).
- `README.md`, `CHANGELOG.md`, `CLAUDE.md`, `docs/roadmap.md`.
- A new setting, or any change to the middleware.

## Files touched

- `explain_errors/rag/retriever.py`
- `evals/run.py`
- `evals/README.md`
- `tests/test_rag.py` (retriever record and pool tests)
- `tests/test_eval_run.py` (handler, overlap, tally, old-format, print_summary tests)
- `tests/_eval_judge_source_helper.py` only if needed for a span test against the
  real fixture app
- `docs/tasks/overlap-stratified-results.md` (this file; Deviations only)

## Acceptance criteria

1. `DJANGO_SETTINGS_MODULE=test_settings python -m django test tests -v 2` passes,
   and the test count is above the baseline of 425.
2. `grep -n "chunk_text\|distance" explain_errors/rag/retriever.py` shows neither
   name inside the candidate dicts or the `extra=` payload.
3. The new record is logged with `logger.debug` (read the file), and no existing
   `logger.warning` call in `retriever.py` changed (`git diff origin/main --
   explain_errors/rag/retriever.py`).
4. `git diff origin/main -- explain_errors/middleware.py README.md CHANGELOG.md
   docs/roadmap.md evals/judge.py` is empty.
5. `grep -c "patch.object" evals/run.py` is the same on the branch as on
   `origin/main`.
6. Judge text is unchanged. From a worktree of `origin/main` and from the branch,
   run the same offline script that loads the fixture app (as
   `tests/_eval_judge_source_helper.py` does, OpenAI mocked), captures each
   fixture's exception, and prints `sha256` of `build_judge_sources(...)[name]`
   for every fixture. The two outputs are identical. Record the command and both
   outputs under Deviations or in the PR.
7. The new tally and the new `print_summary` block report raw integer counts only,
   no rates or percentages (read the code; the tally test asserts integer values).
8. `evals/README.md` has a section on the overlap split with the method, the new
   results-file fields, and "pending" in place of numbers, marked provisional
   because the judge is not yet calibrated. The section states no result counts.

## Tests to add

`tests/test_rag.py` (skip when sqlite-vec is absent, as existing RAG tests do; all
embeddings mocked):

- One DEBUG record per retrieval on `explain_errors.rag.retriever`, captured
  through a handler on the `explain_errors` logger (`assertLogs("explain_errors",
  "DEBUG")` or equivalent), carrying `explain_errors_retrieval` with `top_k` and
  one candidate per pool row; keys exactly `file_path, start_line, end_line, rank,
  survived_cut, returned`; ranks 1..n in distance order.
- `survived_cut` false for ranks above `top_k`; `returned` false for a same-file
  duplicate inside `top_k` and for every row past `top_k`.
- No candidate value and no formatted message contains chunk text.
- The returned chunks equal the dedup of the first `top_k` rows (same as before
  the change), including when the pool holds more rows than `top_k`.
- The store is queried with `max(top_k, CANDIDATE_POOL_SIZE)`.
- No record when RAG is disabled or the index file is missing.
- With the `explain_errors` logger at its default level (not DEBUG), retrieval
  emits nothing at WARNING or above beyond what it did before.

`tests/test_eval_run.py` (offline, no Django fixture app needed except where an
existing subprocess helper is reused):

- `_RetrievalCaptureHandler` keeps the payload of a record carrying
  `explain_errors_retrieval` and ignores records without it.
- `_capture_call` stores `captured["retrieval"]` when a function logs such a record
  on a child of `explain_errors`, and the handler is removed afterwards.
- `run_fixture` puts `"retrieval"` on RAG-on records and not on RAG-off records
  (mock `_capture_call` as `GenerationFailureRecordingTest` does).
- `spans_intersect`: same file with intersecting range (including a shared
  boundary line) is true; same file with disjoint range is false; different file
  with an identical range is false; the same file spelled with a redundant
  component (`a/./b.py`) matches.
- `comparison_overlap`: overlap, no_overlap, `None` retrieval gives unknown, a
  non-`returned` candidate that intersects does not count.
- `tag_overlap`: tags by fixture and run_index; old-format calls without
  `"retrieval"` give unknown; missing segments give unknown.
- `tally_overlap_split`: per group and overlap, wins and both yes counts mapped
  through `rag_on_is_a`; skipped pairs and judge failures excluded; unknown counted
  separately; empty input gives zeroed cells.
- Old-format results: a hand-built results dict with calls lacking `"retrieval"`,
  judgments lacking `"overlap"`, and `judge_sources` lacking `"spans"` runs through
  `tag_overlap`, `tally_overlap_split`, and `print_summary` without raising, and
  every scored comparison is unknown.
- `print_summary` prints the provisional overlap split heading and raw counts on a
  complete run, and does not print it on an incomplete run.
- `_build_judge_source` equals `[(s.label, s.content) for s in _judge_segments(...)]`
  for the fixtures the existing subprocess helper covers, and the spans for the
  function and urls.py segments point at lines whose text matches the segment
  content's first line (extend `tests/_eval_judge_source_helper.py` only if that
  is the least invasive way).

## Docs to update

- `evals/README.md`:
  - New section "Results split by overlap" (after "Results", before "Limitations"):
    what overlap means (a returned RAG-on chunk shares a file and an intersecting
    line range with a judge source segment: failing function, urls.py route,
    named templates, named setting), how it is computed, that unknown
    comparisons (no retrieval record, or results files from before this change)
    are excluded, that counts are raw because cells are small, and how to read it
    (if RAG-on still wins on no-overlap comparisons, overlap is not what drives
    its advantage; if the advantage disappears there, the headline is restated).
    Results: "Pending: no run with this split yet." Mark the split provisional
    until judge-calibration-set passes.
  - "Reading the summary": one bullet for the new block.
  - Results-file fields, in the style of "Judge sources": call `retrieval`,
    judgment `overlap`, `judge_sources[*].spans`, top-level `overlap_split`; all
    additive; older files lack them and load as unknown.
  - "Limitations": one sentence pointing to the new section; keep the existing
    limitation text until numbers land.
- No `CHANGELOG.md` entry: no user-facing behavior change (the package emits one
  new DEBUG record; returned chunks and the prompt are unchanged).

## Roadmap item addressed

`overlap-stratified-results` in `docs/roadmap.md`. Do not edit the roadmap; the
maintainer removes the entry after the numbers land.

## Maintainer follow-up

- Dispatch `evals.yml` after merge to produce the first results file with the
  overlap split, then record the counts in `evals/README.md` as provisional. That
  run is the Verify marker for this item and is not an acceptance criterion here.
- The run on `main` after this change differs from the last baseline in the
  harness's recording only; generator prompt and judge input are unchanged (see
  acceptance criterion 6).

## Deviations

- `build_judge_sources` is not implemented on top of `build_judge_segments`.
  Eleven existing tests in `tests/test_eval_run.py` patch
  `evals.run._build_judge_source` to drive `build_judge_sources` and
  `judge_all` without the fixture app; routing through `_judge_segments`
  would break them, and they may not be changed. `build_judge_sources` keeps
  its original implementation (it calls `_build_judge_source`, which now
  wraps `_judge_segments`), so its signature and output are unchanged.
  `main()` builds segments once and derives the texts from them, as specified.
- Acceptance criterion 6 (judge text unchanged): identical. Script
  `hash_sources.py` (scratchpad, not committed) loads the fixture app,
  drives every fixture through `_capture_call` with `openai.OpenAI` mocked
  and RAG disabled, then prints the sha256 of `build_judge_sources(...)[name]`
  for all 15 fixtures. Run as `python -I hash_sources.py <tree-root>` from a
  worktree of `origin/main` and from this branch; `diff` of the two outputs
  is empty (identical).
- Follow-up after review: `_extract_function_source` and `_extract_url_pattern`
  were removed once nothing in the repository called or imported them; the
  Scope text above is updated to match.
