# Task: retrieval-arms-eval

The scope, the arms, the new fixtures, what to record and the decision rules are
in the retrieval-arms-eval entry in `docs/roadmap.md`. This file adds what that
entry does not say.

## PR sequence

1. The fix-location report, `evals/real_world/fix_locations.py`.
2. The arm switch plus arm (c), ast + RAG, harness-side, with the judge shown
   each arm's retrieved context.
3. Later PRs: arms (b) and (f), then (d) and (e), and the new synthetic fixtures.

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

## Open decision

Arm (f) may go ahead of arm (c) if ranking misses outnumber recall misses.
topunix decides this from the numbers of the fix-location report.

## Known evidence

From `evals/README.md`, at file level: the fix's file was among the recorded
candidates in 24 of 42 RAG-on calls, and among the returned chunks in 9.
