# Task: retrieval-arms-eval

The scope, the arms, the new fixtures, what to record and the decision rules are
in the retrieval-arms-eval entry in `docs/roadmap.md`. This file adds what that
entry does not say.

## PR sequence

1. The fix-location report, `evals/real_world/fix_locations.py`.
2. Arm (c), in two parts:
   - 2a. The judge is shown the retrieved context, on the real-world set. One
     real-world run follows it, to re-baseline arm (a) against RAG-off under the
     new judge source.
   - 2b. The arm switch plus arm (c), ast + RAG, as sub-arms (c1) and (c2),
     harness-side, each judged head-to-head against arm (a). Built, on the
     real-world set: `--arms` with `off`, `a`, `c1` and `c2`
     (`evals/real_world/arms.py`), the pins (`evals/real_world/pins.py`), a check that
     no pin has a line of the fix, one comparison per arm after the first with
     tallies and a summary of its own, `--rejudge` per comparison, the fix-location
     report by arm with the state "pinned", and the `arms` input of the workflow.
     The run with `--arms a,c1,c2` is made: Real-world evals run 52658541296 (see
     "Results of arms c1 and c2" below).
   - 2c. Pins have their own prompt allowance, on the real-world set, harness-side:
     `PIN_MAX_CHARS` in `evals/real_world/replay.py`. The retrieved chunks keep the
     room they have in arm (a). In the fix-location report, "pinned" counts only a
     pin that the prompt carried.
3. Arm (b), ast only, as sub-arms (b1) and (b2), harness-side. Built, on the
   real-world set: `--arms` with `b1` and `b2`, which have the pins and the pin
   allowance of (c1) and (c2) and do not retrieve, `RETRIEVING_ARMS` in
   `evals/real_world/arms.py` as the one place that says which arms do, the check that
   no pin has a line of the fix, retrieval failures counted only in arms that retrieve,
   and the fix-location report with the states "pinned" and "not pinned". No run has
   been made with them yet.
4. Later PRs: arm (f), then (d) and (e), and the new synthetic fixtures.

## Landing states

A location is an entry of a fixture's `expected_fix_locations`. A candidate is a
chunk that the retrieval of a RAG-on call recorded. It matches a location at
chunk level when it is the same file and its line range overlaps the location's
span, and at file level when it is the same file. A location given as a bare
path spans the whole file.

The states are checked in this order, using the recorded `returned` and
`survived_cut` flags and not a recomputed cut:

1. **retrieved**: a matching candidate has `returned` true.
2. **dropped by dedup**: none was returned, but a matching candidate has
   `survived_cut` true, and the one-chunk-per-file dedup dropped it.
3. **ranking miss**: a matching candidate exists, and all of them ranked below
   the cut.
4. **recall miss**: no matching candidate is among those recorded.
5. **no record**: the call's `retrieval` is null, or its paths cannot be
   relocated.

A call's own state is the best state among its locations, in the order above.

## Decisions

Dated 2026-12-28. All are topunix's decisions.

- Arm (c) goes before arm (f). At chunk level, ranking misses (15, or 18 with
  those dropped by dedup) do not outnumber recall misses (21).
- Arm (c) is built as two sub-arms, harness-side: (c1) pins the innermost
  project frame only, (c2) pins every project frame. The breakdown has the fix
  in the innermost project frame in 4 of the 13 missed fixtures and in another
  project frame in 5. This also gathers the evidence for owner decision (a) of
  pinned-frame-retrieval in `docs/roadmap.md`; it does not make that decision.
- PR 2 is split into 2a and 2b, so that the change to the judge's source is
  measured apart from the new arms.
- The judge's source for a comparison is shared: the fixture's fixed segments plus
  the context of both calls, as one section that does not say which side had which
  chunk.
- (c1) and (c2) are judged head-to-head against arm (a), not against RAG-off.
- The judge is shown the retrieved context on the real-world set only for now. The
  synthetic harness is unchanged.
- The first arm listed in `--arms` is the baseline.
- A pin has no extra label in the prompt. This differs from the shape in
  pinned-frame-retrieval, which labels it as the failing location, and is left to that
  change.
- (c2) pins the innermost frame first, then outward.
- The fallback window of a pin is `FRAME_CONTEXT_LINES`, ten lines on each side. It
  does not settle owner decision (b) of pinned-frame-retrieval.
- Pins survive a retrieval failure: the call keeps them, without retrieved chunks.
- Pins have their own allowance of 6,000 characters, apart from the retrieved chunks'
  budget, so that a (c) arm differs from arm (a) by its pins alone. The measured
  reason: under the shared budget, (c2) left no room for retrieved chunks in about 11
  of the 14 fixtures, and cut off the pin that holds the fix in 2.

Dated 2027-01-02. These are topunix's decisions.

- No decision rule is applied to the results of arms (c1) and (c2), which are
  provisional until judge-calibration-set passes.
- The queue order is unchanged.
- Over two runs, the results lean to pinning the innermost project frame only, on
  cost. That is a leaning, not a decision. Judged head to head the two drew, (c2)
  doing better where the fix is in another project frame and (c1) where it is in
  the innermost one, so the leaning to the innermost frame only, on cost, stands
  and is still not a decision.

Dated 2027-01-02, on arm (b). topunix delegated this call.

- Arm (b) is built before arm (f). It is small now that the pins exist, and it needs no
  design decision, while arm (f) does. This reorders two PRs inside this task. The
  roadmap queue is unchanged, and the call rests on no provisional result.
- (b) is two sub-arms, so that each differs from its (c) twin by the index alone: (b1)
  from (c1), and (b2) from (c2).
- The index is still built or reused in every run, even if no arm of the run retrieves.
- `retrieval` is `null` in a (b) call. That is not a retrieval failure, and the call is
  not counted as one.
- The fix-location report has two states for a (b) arm, "pinned" and "not pinned", and
  no best rank.

## Known evidence

From `evals/README.md`, at file level: the fix's file was among the recorded
candidates in 24 of 42 RAG-on calls, and among the returned chunks in 9.

## Fix-location breakdown

From `real-world-20261227T144718Z.json` (Real-world evals run 52121935166,
harness at 97331d4, runs 3, seed 42), produced by `fix_locations.py` at 597f613.
`top_k` was 4, with 20 candidates recorded per call. Retrieval was the same in
all 3 runs of every fixture. The file-level counts reproduce the 24 and 9 in
`evals/README.md`.

Totals, RAG-on calls:

| State | Chunk level | File level |
|---|---|---|
| retrieved | 3 | 9 |
| dropped by dedup | 3 | 0 |
| ranking miss | 15 | 15 |
| recall miss | 21 | 18 |
| no record | 0 | 0 |

By location, chunk level, 3 calls each. "Frame" says whether the location
contains the traceback's innermost project frame, another project frame, or
none; it was worked out by hand with the harness's frame mapping and is not
part of the report.

| Fixture | Location | State | Best rank | Frame |
|---|---|---|---|---|
| authentik-13464 | reddit.py:get_access_token | ranking miss | 6 | other |
| inventree-8796 | fields.py:contribute_to_class | recall miss | | none |
| linkding-1348 | assets.py:_generate_asset_filename | ranking miss | 5 | none |
| linkding-568 | feeds.py:sanitize | dropped by dedup | 2 | innermost |
| nautobot-8025 | relationships.py:get_relationships_with_related_objects | ranking miss | 5 | innermost |
| nautobot-8885 | utils.py:run_kubernetes_job_and_return_job_result | ranking miss | 6 | innermost |
| nautobot-8885 | jobs_console_log.py:JobConsoleLogExecutor | recall miss | | none |
| netbox-21045 | signals.py:sync_cached_scope_fields | recall miss | | other |
| netbox-21358 | tables.py:TokenTable | retrieved | 1 | none |
| netbox-21893 | panels.py:ObjectsTablePanel | recall miss | | none |
| saleor-9978 | actions.py:automatically_fulfill_digital_lines | recall miss | | innermost |
| wagtail-10819 | user_objects_in_workflow_moderation.html | recall miss | | none |
| wagtail-10819 | workflow_objects_to_moderate.html | recall miss | | none |
| wagtail-9160 | images.py:BaseListingView.get_context_data | recall miss | | other |
| wagtail-9561 | fields.py:to_python | ranking miss | 8 | other |
| zulip-26055 | view.py:get_pull_request_review_body | recall miss | | other |

- Of the 13 fixtures whose fix chunk was not returned, the fix is in the
  innermost project frame in 4, in another project frame in 5, and in no frame
  in 4.
- All ranking misses were at rank 5 to 8.
- These results are provisional, as the roadmap entry requires.

## Results of arms c1 and c2

Provisional, as the roadmap entry requires. Run 2: Real-world evals run 52658541296,
`real-world-20261230T022607Z.json`, harness at 9845351, runs 3, seed 42. For the
rest, see "Real-world set (provisional)" in `evals/README.md`. (c1) and (c2) were
each judged against (a). They were not judged against each other in runs 1 to 4.
Run 5 (below) does it.

| Against arm (a) | Arm wins | (a) wins | Ties |
|---|---|---|---|
| (c1), overall | 26 | 9 | 6 |
| (c1), fix in traceback | 21 | 5 | 3 |
| (c1), fix outside traceback | 5 | 4 | 3 |
| (c2), overall | 20 | 7 | 14 |
| (c2), fix in traceback | 16 | 5 | 8 |
| (c2), fix outside traceback | 4 | 2 | 6 |

Where the fix location landed, in calls at chunk level:

| State | (a) | (c1) | (c2) |
|---|---|---|---|
| pinned | 0 | 12 | 24 |
| retrieved | 3 | 3 | 3 |
| dropped by dedup | 3 | 0 | 0 |
| ranking miss | 15 | 9 | 3 |
| recall miss | 21 | 18 | 12 |

Wins by where the fix sits in the traceback, as arm wins, (a) wins, ties:

| Fix location is in | Fixtures | (c1) | (c2) |
|---|---|---|---|
| the innermost project frame | 4 | 8, 2, 2 | 7, 1, 4 |
| another project frame | 5 | 10, 3, 1 | 8, 3, 3 |
| no frame | 5 | 8, 4, 3 | 5, 3, 7 |

Run 4, a second arms run (provisional): Real-world evals run 52675649666,
`real-world-20261230T043410Z.json`, harness at 9845351, runs 3, seed 43.

| Against arm (a) | Arm wins | (a) wins | Ties |
|---|---|---|---|
| (c1), overall | 20 | 12 | 9 |
| (c1), fix in traceback | 15 | 9 | 5 |
| (c1), fix outside traceback | 5 | 3 | 4 |
| (c2), overall | 18 | 10 | 10 |
| (c2), fix in traceback | 16 | 4 | 6 |
| (c2), fix outside traceback | 2 | 6 | 4 |

Runs 2 and 4 together, which are independent generations (provisional):

| Against arm (a) | Arm wins | (a) wins | Ties | Fixtures ahead, behind, level |
|---|---|---|---|---|
| (c1) | 46 | 21 | 15 | 9, 3, 2 |
| (c2) | 38 | 17 | 24 | 7, 1, 6 |

Run 3 judged every pair of run 2 again (provisional): Real-world evals run
52675588117. Over the 81 comparisons judged in both, the judge gave the same
verdict in 61 (75%), with Cohen's kappa 0.58. 4 changed from one side to the other
and 16 changed to or from a tie. It was 33 of 40 for (c1) and 28 of 41 for (c2).
This is the judge's agreement with itself, not with a human. For the rest, see
"Real-world set (provisional)" in `evals/README.md`.

Run 5, (c2) against (c1) head-to-head (provisional): Real-world evals run
53332146896, `real-world-20270102T175528Z.json`, harness at 4001845, runs 3,
seed 42. (c1) is the baseline.

| (c2) against (c1) | (c2) wins | (c1) wins | Ties |
|---|---|---|---|
| Overall | 16 | 14 | 12 |
| Fix in traceback | 13 | 11 | 6 |
| Fix outside traceback | 3 | 3 | 6 |

Wins by where the fix sits in the traceback, as (c2) wins, (c1) wins, ties:

| Fix location is in | Fixtures | (c2), (c1), ties |
|---|---|---|
| the innermost project frame | 4 | 3, 7, 2 |
| another project frame | 5 | 10, 3, 2 |
| no frame | 5 | 3, 4, 8 |
