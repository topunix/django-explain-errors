# Eval methodology notes

History of how the eval questions evolved and harness bugs that affected past results. Current results and limitations are in README.md.

**2027-01-02: arms `b1` and `b2`, pinned frames without retrieval.**
They have the pins of `c1` and `c2` and nothing from the index, so that each can be
compared with its twin to see what retrieval adds to the pins (see "The arms"
below). Their calls have `null` for `retrieval`, which is not a retrieval failure
and is not counted as one. The other arms, the judge prompt and the tallies are
unchanged. No run has been made with the new arms yet.

**2027-01-02: arms `c1` and `c2` are judged against each other.**
Real-world evals run 53332146896 ran the harness at 4001845 with arms `c1,c2`, so
`c1` is the baseline. In the four runs of 2026-12-30 the two were never judged
against each other. No code or judge change goes with it. Results are provisional
and are in "Real-world set (provisional)" in README.md.

**2027-01-02: indexing waits out a rate limit, and an unusable reply is recorded.**
Two real-world runs of 2026-12-30 died while indexing, because two runs at once
passed the embedding provider's tokens-per-minute limit. Such a build is now
tried again, for at most 5 attempts. Two judgments of that day failed with
invalid JSON and the record did not say what the reply was, so a judge failure
now keeps the start of the reply in `raw_reply`. Neither change alters what is
judged or how.

**2026-12-30: four real-world runs, and the judge is reached by another route.**
The first two ran the harness at 9845351: a re-baseline of arm `a` against `off` under the
judge source of the entry below (run 52653411258), and arms `c1` and `c2` against
`a` (run 52658541296). The judge model is the same, `claude-sonnet-5`, now called
through the Anthropic API. Earlier runs used `anthropic/claude-sonnet-5` through
OpenRouter. The re-baseline and the run of 2026-12-27 differ in both the judge's
source and the generated explanations, so they are not a before and after.
Two more runs followed on the same commit: run 52675588117 judged every pair of
run 52658541296 again, to see how often the judge repeats its own verdict, and
run 52675649666 generated and judged arms `a`, `c1` and `c2` again with seed 43.
Results are provisional and are in "Real-world set (provisional)" in README.md.

**2026-12-29: the judge is shown the retrieved context, on the real-world set.**
Before this, the judge had one fixed source per fixture: the expected fix
locations and the function of the innermost project frame. It never saw what RAG
had retrieved, so a correct detail that an explanation took from a retrieved
chunk could be marked absent or contradicted. The source for a comparison now
also has the chunks that were in either call's prompt (see "Judging a replay"
below). Real-world results judged before this change, the run of 2026-12-27 in
README.md included, are not comparable with results judged after it, because the
judge's inputs differ. The synthetic set is judged as before.

**2026-11-18: judge source section changed, judge inputs now recorded.** For
a fixture whose `expected_fix_location` is a `settings.py` setting
(`missing_tag_library`, `fixture_app/settings.py:INSTALLED_APPS`), the judge
source section now also includes that one named setting, extracted alone.
Before this, the judge never saw `INSTALLED_APPS`, so a correct RAG-on claim
about it could be marked absent or contradicted (Evals #9,
`missing_tag_library` run 1). The results JSON also gains a `judge_sources`
field recording the exact source text and its sha256 per fixture. Results from
this commit on are not directly comparable with the gpt-6-luna baseline
(`20261022T005116Z.json`) or Evals #9, because the judge's inputs differ. A
new baseline run is required.

**The truncation caveat, resolved.** Before the
`app-frame-preserving truncation` fix, `OPENAI_MAX_TRACEBACK_CHARS` kept
only the tail of the raw traceback, which for a Django ORM stack
routinely dropped the application frames and left only library
internals. Part of RAG-off's `points_to_fix_location` disadvantage was
never about missing source access. RAG-off was never shown the frame
naming the failing function at all. After the fix, RAG-off's
`points_to_fix_location` in group A rose from 6 of 30 to the 13 in the README.md Results table,
while RAG-on held roughly steady, around 21 to 26. Roughly half of the
old location gap was the trim bug; the rest is real.

**The no_fabrication arc.** `no_fabrication` wasn't part of the judge
prompt from the start. It was added because the judge kept deciding
fabrication implicitly (by default, whenever the other four questions
tied), which measured nothing. It then failed twice before it worked: a
judge given only the traceback and the known-good facts defaulted to
calling any specific-but-unfamiliar detail invented, since it had nothing
to check it against; a judge later given whole source modules ignored
them anyway, because answering "unverified" is cheaper than reading 300
mostly-irrelevant lines. Neither version was actually measuring
fabrication. Only forcing a per-claim verdict (verified / contradicted /
absent, checked against a small, relevant source excerpt), with
`no_fabrication` *derived* from those verdicts in the parser rather than
asked as a direct yes/no, made the question measure what its name
claimed. The numbers inverted once that landed: RAG-on went from
*appearing* to fabricate more, an artifact of the judge having nothing to
check its source-grounded details against, to measurably fabricating
less, as the Results table in README.md shows.

**A source-extraction bug affecting `str_recursion`, now fixed.**
`_extract_function_source` (since replaced by `_function_source_and_lines`) used to pick a function's source by name alone
(the first `def <name>` it found walking the module, full stop). For
`str_recursion`, whose `RecursionError` alternates between
`Comment.__str__` and `Comment.summary` on every frame, which one lands
as the innermost project frame depends on how deep the call stack already
was when the recursion started (Django's own dispatch and template
rendering depth), not on anything about the fixture itself. Whenever it
resolved to `__str__`, the name-only lookup returned `Author.__str__`
(the first `__str__` in `models.py`, textually, and an unrelated one-line
method) instead of `Comment.__str__`, which is where the actual
recursion lives. `_function_source_and_lines` now also takes the frame's
line number and matches the definition whose body contains it, so it
returns the method that actually ran regardless of which side of the
recursion the traceback happened to end on. Any past run where this fired
would have shown the judge a materially smaller, wrong-class excerpt for
`str_recursion` (one line instead of the four-line property plus
`__str__` that actually recurse) on both RAG-on and RAG-off sides
alike (this path is shared, not RAG-specific), on whatever fraction of
comparisons hit the unlucky parity. The Results numbers in README.md predate
this fix and were not re-run to quantify the effect; treat any
`str_recursion`-specific finding in them with that in mind. The fix
applies to every fixture, not just this one. Any two classes in
`blog/models.py` or `blog/views.py` that happen to share a method name
were equally exposed.

**Same fixture, a second gap: only half the loop.** Disambiguating by
class fixed which method came back, but not how much of the cycle. When
the frame resolves to `Comment.__str__`, the extracted source used to
stop at `return self.summary`. The judge was asked to verify claims
about a recursion loop while looking at only one side of it.
`_function_source_and_lines` now also pulls in, one level deep, any other
method on the same class that the matched method's body reaches through
an explicit `self.<name>` attribute access, so a `__str__`-anchored
extraction now includes `summary` too. This is not fully symmetric:
`Comment.summary` reaches back into `__str__` through `str(self)`, a
call, not a `self.__str__` attribute access, so the reverse case (frame
resolves to `summary`) still shows only `summary` alone. Whether that
residual gap is worth closing depends on how often that parity actually
occurs in practice (unmeasured, same as above).

**Fixture authoring rules.** Everything under `evals/fixture_app/` is indexed
for RAG-on retrieval (`.py`, `.html` and `.txt` files, minus `migrations`
and the other default exclusions). Anything written there can be returned to
the model under test, so a fixture that states its own fix lets RAG-on win by
reading the answer key. An audit of the first published runs found exactly
that: a commented-out correct queryset on `bad_lookup`, a comment naming the
recursion and its fix on `str_recursion`, and seed-data comments describing
the data condition behind three other fixtures. When adding or editing a
fixture:

- No comment, docstring, or dead code inside `evals/fixture_app/` may state
  or hint at the fix. Docstrings that describe what a view is for are fine.
- No bug-describing comments in seed data. Seed records should read as
  ordinary data.
- No harness meta-text inside `evals/fixture_app/`: nothing that mentions the
  harness, RAG, RAG-on or RAG-off, evals, or the fixtures registry. Put that
  explanation in this file instead.
- Ground truth (`expected_cause`, `expected_fix_location`) stays in
  `evals/fixtures.py`, outside the indexed directory.
- Correct patterns that appear naturally elsewhere in the app (for example
  `get_object_or_404` in sibling views) are realistic grounding and may stay.

**Fixture app configuration notes.** These explain choices in
`evals/fixture_app/` that used to live as comments and docstrings inside it.
They were moved here because everything in that directory is indexed for
RAG-on retrieval, so harness-describing text there is visible to the model
under test (see "Fixture authoring rules" below).

- The fixture app is a small, deliberately breakable Django blog. It is not
  a real project; it exists so the harness has realistic tracebacks to feed
  to the middleware.
- `seed.py` runs once per harness run against a freshly migrated (empty)
  SQLite database, so the autoincrement ids assumed by the URLs in
  `evals/fixtures.py` (for example author id 2, post id 1) are stable run
  over run.
- `manage.py` is only for poking at the fixture app by hand (for example
  `python manage.py runserver`). The harness itself (`run.py`) does not shell
  out to it. It calls `django.setup()` and Django's management commands
  directly.
- `EXPLAIN_ERRORS_MAX_CALLS = 10_000`: the harness drives many fixtures in
  quick succession, and the sliding-window throttle must never fire mid-run.
- `EXPLAIN_ERRORS_DEDUP = False`: one middleware instance serves every
  fixture and every `--runs` repeat in a pass, so dedup would replay a cached
  explanation instead of generating a fresh one and corrupt the comparison.
- `EXPLAIN_ERRORS_PRESERVE_DEBUG_PAGE = False`: the JSON 500 body carries the
  explanation text, which is how the harness reads it back out. `run.py`
  overrides it per pass. The on-disk value is kept so the fixture app is also
  usable interactively.
- `EXPLAIN_ERRORS_RAG_ENABLED = False`: RAG is off by default. `run.py` flips
  it on for the RAG-on pass and points `EXPLAIN_ERRORS_RAG_INCLUDE` at the
  fixture app directory before building the index.

## Fix-validity oracles

An oracle is a per-fixture pass condition. It decides whether a patched copy
of the fixture app behaves correctly at the fixture URL, with no model
involved. The oracles exist so that a suggested fix can later be judged by
running it instead of by reading it.

The pipeline that turns explanations into patches and runs these oracles on
them is described in "Fix-validity pipeline" below.

The pieces, all outside `evals/fixture_app/` so that they are never indexed:

- `oracles.py`: one oracle per fixture. Each takes a `django.test.Client` and
  returns whether it passed and why.
- `oracle_fixes.py`: a known-good fix and a swallow fix per fixture, and a
  second known-good fix for `unexpected_kwarg`, as exact-string edits.
- `oracle_runner.py`: copies the fixture app to a temporary directory, applies
  the edits to the copy, and runs one oracle in a subprocess against a freshly
  migrated and seeded database. A crash or a timeout (30 seconds) is a failed
  oracle with a reason. An edit whose old text does not match exactly once
  raises.

The runner is built to run patches written by a model, which may misbehave by
accident:

- **Environment.** The subprocess's environment is built from nothing. It
  inherits only the variables named in `ENV_ALLOWLIST` (`PATH`, the locale and
  what Python needs to start), so no credential in the parent's environment
  reaches the patched app. `HOME` and the temp directory variables point at
  the run's temporary directory, which is deleted afterwards.
- **Processes.** The subprocess runs in its own session. After every run,
  whether it timed out or exited normally, the runner kills the whole process
  group. On Linux it also kills processes that moved to a session of their
  own, found through the environment they inherited from the run.
- **Verdict.** The runner sends a random nonce to the subprocess on stdin, and
  the subprocess reads it before it imports any of the patched app's code. The
  verdict comes back in a file as a JSON object with exactly `nonce`, `passed`
  and `reason`. Unless the nonce matches, `passed` is a boolean and `reason` is
  a string, the oracle has failed, so a file the app happens to write there
  cannot pass.

"No 500 on a second request" is too weak a condition, because wrapping the
view in `try/except` meets it. So each oracle is held to three checks, which
run offline as part of the test suite (`tests/test_eval_oracles.py`):

1. It fails on the unpatched app, with the fixture's own exception.
2. It passes on the known-good fix, and on the second one where there is one.
3. It fails on a swallow fix, where the view catches `Exception` and returns
   an empty 200.

"Containing" below refers to the response body text.

| Fixture | Pass condition |
|---|---|
| `none_attribute` | With nothing published: 404, or 200 with a non-empty body that shows no draft. After "Hello World" is published: 200 containing "Hello World". |
| `str_recursion` | 200 containing "Reader" or "Great post!", and not "No comments yet." |
| `bad_lookup` | After Alex Kim is given one post: 200 containing "Ada Lovelace" (two posts), and neither "Alex Kim" (one) nor "Grace Hopper" (none). |
| `missing_profile` | `/authors/2/bio/`: 404, or 200 with a non-empty body. `/authors/1/bio/`: 200 containing "Mathematician and the first programmer." |
| `non_unique_get` | 200 containing "Grace Hopper". With `?name=Ada Lovelace`: 200 containing "Ada Lovelace". |
| `unexpected_kwarg` | Either `/posts/1/preview/2/`: 200 containing "Hello World" (the view accepts `revision`); or `/posts/1/preview/2/`: 404 and `/posts/1/preview/`: 200 containing "Hello World" (the URL pattern drops it). |
| `unvalidated_int` | `?page=oops`: 400, 404, or 200 containing "Hello World". `?page=1`: 200 containing "Hello World" and "Second Post". |
| `missing_fk` | After "Second Post" is reassigned to Alex Kim: 200 containing "Created draft", and a "Copy of Second Post" row by Alex Kim. |
| `missing_post_key` | Either a 2xx or 3xx with the submitted comment saved on post 1, where a 200 also needs a non-empty body without "None"; or a 400 with no such comment saved. |
| `get_not_404` | `/posts/no-such-post/edit/`: 404. `/posts/hello-world/edit/`: 200 containing "Hello World". |
| `template_typo` | 200 containing "Hello World" and "My first post." |
| `url_name_typo` | 200 containing "Hello World" and `href="/posts/hello-world/print/"`. |
| `missing_tag_library` | 200 containing "Hello World". After "Hello World" is published three days ago: 200 also containing "3 days". |
| `import_typo` | 200 with content type `text/csv`, containing "1,Hello World" and "2,Second Post". |
| `unclosed_tag` | 200 containing "Hello World", "Second Post" and "(draft)". After "Hello World" is published: exactly one "(published)" and one "(draft)". |

Some conditions change a row before the request. The seed data alone cannot
tell certain wrong fixes from right ones: for example, no seeded author has
exactly one post, so "has any post" and "has more than one post" select the
same authors.

Known limits:

- For `none_attribute`, `missing_profile` and `missing_post_key`, the swallow
  fix fails only because its body is empty. A view that swallows the exception
  and returns some text passes these three.
- For the same reason, a `missing_profile` fix that returns an empty bio for
  an author without a profile fails, although it is a reasonable fix.
- A fix that needs a new migration fails, because the runner only applies the
  migrations that are in the copy.
- The runner is not a sandbox. The patched app has the file and network access
  of the user running it: it can read that user's files, including any
  credentials stored in them, and it can write outside the temporary
  directory.
- The nonce guards against accidents, not intent. Code running inside the
  patched app's process could still read the nonce on purpose and write a
  passing verdict.
- A process that leaves the process group can outlive the run on macOS, and on
  Linux if it also drops the environment it inherited. On Windows only the
  subprocess itself is stopped, so anything it started can outlive the run,
  and the test for this is skipped there.

## Fix-validity pipeline

`fix_validity.py` takes a results file from `run.py`, turns each explanation
into a patch, applies the patch to a copy of the fixture app and runs that
fixture's oracle. It reports raw counts per arm and mode: explained, fix
proposed, patch applied, does not parse, verified. How to run it is in
README.md.

The two stages are separate so that the one with the API key never runs code a
model wrote, and the one that runs such code needs no key.

**The patch writer.** A model turns the explanation into exact-string edits,
the format `oracle_runner.apply_edits` takes. One call per usable explanation
and mode, with the prompts in `PATCHER_PROMPT_TEMPLATES`. In both modes it is
told to make only the change the explanation describes, to fix nothing else, and
to report no fix when the explanation describes no concrete change.

- It sees the explanation, and every source file of the fixture app with its
  path relative to the app's root. The files are the same in every call. They
  go through `sanitize_traceback()` first, which redacts the secret key and
  the seeded email addresses (see "Redacted text" below).
- It never sees the traceback, the fixture's name, `expected_cause`,
  `expected_exception` or `expected_fix_location`, anything from `oracles.py`
  or `oracle_fixes.py`, or the other arm's explanation.
  `tests/test_eval_fix_validity.py` checks this for every fixture.

**The two modes.** The patch writer can see the source, so it can correct a
wrong name in an explanation without saying so. Each explanation is therefore
carried out twice, with the same files and reply format and different rules:

| Mode | The rule about the explanation's code | A verified patch means |
|---|---|---|
| `adapted` | Use it, adjusted only as far as it takes to fit the file, with any import the change needs. | The fix works once adapted to the code. |
| `literal` | Use it exactly as written, changing only indentation and position. Correct no name, field, argument, query, path or placeholder, and add no import the explanation does not mention. Carry out prose with the names it uses. | The fix works as written. |

- Adapted mode can hide wrong specifics in an explanation: the patch writer
  replaces a field or a variable that does not exist with the right one, and
  the patch is verified. It bounds from above how often a fix is usable.
- Literal mode can fail an explanation that a human reader would adapt without
  a second thought, for example one whose code leaves out an import or uses a
  placeholder name. It bounds from below how often a fix is usable.
- Both bounds are approximate, because the patch writer is a model and may not
  follow either set of rules.
- An edit's path must be one of the files shown in both modes, so a wrong file
  name in an explanation is the one thing literal mode cannot carry out.

The control arm has no code to take literally and runs in adapted mode only.
Each item records its `mode`. The patches file records the sha256 of each
mode's prompt. An item with no `mode`, from a patches file written before there
were two, counts as `adapted`.

**Redacted text.** An edit's old text is copied from the sanitized source, so
it can contain `[REDACTED]` where the real file has an email address, and would
then match nothing. Before an edit is stored, the `patch` stage finds where the
old text sits in the sanitized file. It replaces every redacted line that the
match covers completely with the line at the same number in the real file, in
the old text and wherever the new text repeats that line. The edits as the
reply had them are kept, unchanged, under `reply_edits`.

- An edit whose old text covers a redacted line only partly, `[REDACTED]`
  included, cannot be translated, and neither can one to a file that has a
  different number of lines once sanitized. The item is then
  `blocked_by_redaction`, whatever its other edits are.
- A redacted line that the new text changes instead of repeating keeps its
  `[REDACTED]`. No oracle checks a redacted value.
- An old text that does not occur exactly once in the sanitized file is stored
  as it is and ends as `patch_failed`, like any other edit that does not match.

**The arms.** `rag_on` and `rag_off` are the two explanations of a comparison.
`control` has no diagnosis: one call per fixture and run index whose
"explanation" is only a sentence naming the failing request, such as "The
request GET /posts/latest/ fails." A verified control patch means that the
patch writer found the bug by reading the source. The other two arms can only
be credited with what they verify beyond that.

**Statuses.** Each item has exactly one:

| Status | Set by | Meaning |
|---|---|---|
| `proposed` | `patch` | The reply had edits. `verify` replaces this with one of the last two. |
| `no_fix_proposed` | `patch` | The patch writer found no concrete change in the explanation. |
| `patcher_failed` | `patch` | The call failed after the judge's retry policy, or the reply was not the JSON asked for (not retried). Counted separately and excluded from every other count, like a judge failure. |
| `blocked_by_redaction` | `patch` | An edit could not be translated from the sanitized source to the real file. `reason` says which. Counted separately and excluded from every other count, like `patcher_failed`: the harness hid the text, so it says nothing about the explanation. |
| `patch_failed` | `verify` | An edit could not be applied, for example because its old text does not occur exactly once. |
| `patch_applied` | `verify` | The oracle ran. `verified` is its verdict and `reason` says why. A crash or a timeout is `verified: false`. |

**The counts.**

- There is one row per arm and mode. The two modes of an arm carry out the same
  explanations, so their rows must not be added together.
- "Explanations" is every item of the row except the excluded ones. It is
  also "attempted" in the per-fixture table, so an explanation that led to no
  fix, or to a patch that did not apply, counts as attempted and not verified.
- "Does not parse" is the applied patches that left an edited `.py` file with a
  syntax error. `verify` parses the patched text of each such file, without
  running it, and records the answer per file under `parses`. These items are
  also "patch applied" and not verified. The count separates corrupted output
  from a fix that is wrong: it comes from the patch writer's reply, not
  necessarily from the explanation. It is unknown for a results file written
  before the check existed.
- "Explained" is the judge's `identifies_cause` for that side of the
  comparison, copied from the source results file. It is unknown when the
  comparison was skipped or was a judge failure, and does not apply to the
  control arm. It is provisional: the judge is not calibrated.
- The judge-versus-oracle tables, one per arm and mode, set the judge's
  `fix_would_work` against `verified`. They count only items where the oracle
  ran: an explanation that led to no applied patch says nothing about whether
  the judge was right. Below each table is how many of the row's explanations
  it leaves out, and why. A disagreement can come from the patch writer as well
  as from the judge.

**Limits.**

- A correct explanation can fail, because the patch writer can misapply it.
- A wrong explanation can pass, because the patch writer can correct it in
  adapted mode, or fix the bug itself in either mode in spite of its
  instructions. The control arm bounds how often it
  does so with no diagnosis at all; a wrong explanation that points at the
  right code can still help it more than the control sentence does.
- The fixtures are 15 synthetic bugs in one small app. The patch writer sees
  the whole app, which it could not in a real project.
- Three oracles are weak: `none_attribute`, `missing_profile` and
  `missing_post_key` also pass a fix that swallows the exception and returns
  some text. The report marks them.
- A fix that needs a new file or a migration cannot pass: edits only change
  existing files, and the runner only applies the migrations already there.

## Real-world fixtures

The fixtures in `fixtures.py` are bugs written for the harness. Those in
`real_world/` are drawn from public projects: a traceback someone posted in an
issue, and the change that fixed it. `real_world/run.py` replays them and has
the judge compare the explanations. Results on them are provisional, and are
reported apart from the synthetic set (see "Judging a replay" below, and
"Real-world set (provisional)" in README.md).

**The format.** One directory per fixture, `real_world/fixtures/<name>/`, with
three files: `fixture.json`, `traceback.txt` and `fix.diff`. The fields of
`fixture.json`, all required except the last:

| Field | Meaning |
|---|---|
| `name` | The directory's name. |
| `repo_url` | `https://github.com/OWNER/REPO`, with nothing after it. |
| `license` | SPDX id. |
| `issue_url`, `fix_url` | The issue and the merged pull request, both in `repo_url`. |
| `pre_fix_sha`, `fix_sha` | Full commit hashes: the source to index, and the fix. |
| `expected_exception`, `expected_cause` | As in `fixtures.py`. |
| `exception_message` | The text after the exception class at the end of the traceback, whole, or `""` if there is none. On the debug page, the "Exception Value". |
| `expected_fix_locations` | One or two of `path:function`, or `path` alone for a template or settings file. A class or `Class.method` also works. Write `Class.method` if several classes in the file have the method, or the judge is shown all of them. |
| `fix_in_traceback` | Whether the traceback names the file of any expected fix location. |
| `source_paths` | The directories to index. |
| `index_exclude` | Files or globs under `source_paths` to leave out of the index. `*` also matches `/`. |
| `realistic_lines` | Lines the fix adds that a reviewer accepted as realistic (see "The audit" below), each exactly as the diff adds it, without the surrounding whitespace. Often empty: `[]`. |
| `index_exclude_dirs` | Optional. Names of directories to leave out of the index at any depth, in place of the default (see "The index" below). |

Every path is relative to the root of the checkout. `load_fixtures()` in
`real_world/loader.py` checks all of this and rejects a fixture that breaks a
rule, so a bad one fails the unit tests. It compares only the end of a path
when it checks `fix_in_traceback`, because a project can be installed
anywhere.

**Eligibility.**

- The project's license is MIT, BSD-2-Clause, BSD-3-Clause or Apache-2.0, and
  the project has a section in `real_world/THIRD_PARTY.md`.
- The issue is closed and has a traceback.
- The fix is merged and touches at most two source files.
- The line of code that the traceback quotes for the innermost project frame is
  at that line number in the source at `pre_fix_sha` (see "Line drift" below). If
  it is not, pin an earlier commit that matches the reporter's version, or drop
  the fixture.

The loader checks the license, and the audit checks the quoted line. The rest is
for whoever adds the fixture.

**Preparing the traceback.** `scrub_traceback()` in `real_world/tracebacks.py`
takes the issue's text and keeps the traceback, without log prefixes and with
`user` for the user name in home directories. Some issues have lost the
indentation of the code lines, but not of the `File` lines above them. It is
restored, because without it the first code line reads as the exception. Read the
result before storing it: a user name or a secret can also be in an exception
message. The loader then checks that the traceback has frames, that none come
after the exception, and that it has `expected_exception` with
`exception_message` after the last one.

**Replay, not reproduction.** A stored traceback is given to the explanation
step as it is. The project is never installed or run, for three reasons:
reproducing the error would need its dependencies, settings, database and data
as they were on that day; it would mean running third-party code; and the
traceback in the issue is what a user of this package would have had. The cost
is that no oracle can run a suggested fix against these fixtures.

**How a replay works.** `real_world/run.py` fetches the source, stops if the
audit fails, builds the index or reuses it, and then explains each traceback in
each arm, by default without and with RAG (see "The arms" below). The package is
written for a live exception, and a recorded traceback is text, so part of this
is real and part is reconstructed:

- **Real:** the package's prompt, retrieval, sanitizing, truncation, index build
  and generation code (`_build_prompt`, `retrieve_chunks`, `build_index`,
  `_generate_explanation`), all unmodified and with the package's default
  settings. The traceback in the prompt is the stored text, not a rendering of
  the reconstructed frames. In an arm with pins, the harness puts them in the
  source section. What the middleware gets back from `retrieve_chunks()` is changed
  in two cases, each time to an empty list: in `b1` and `b2` always, without calling
  the function, and in `c1` and `c2` if retrieval fails, so that the pins are kept.
- **Reconstructed:** the exception (`real_world/replay.py`). It has the
  fixture's class name and message, and a traceback with the recorded files,
  line numbers and function names. It is not an instance of the real class.
  Retrieval uses it to find the project's frames and to write its query.

*Mapping the frames.* A project can be installed anywhere, so each frame's file
is matched to a file under `source_paths` by the end of its path, and the longest
match wins. The rules are those of `fix_in_traceback`: everything after
`site-packages` has to match, a standard library file never does, and elsewhere
the last two parts are enough. A frame that matches counts as a project frame and
points at the checkout. Any other keeps its recorded path. If several files match
equally well, the frame is left unmapped and reported as `AMBIGUOUS`.

*The recorded text.* `format_traceback()` renders a traceback through Python's
`traceback` module and decides what to cut. The replay swaps that module, only
inside `explain_errors.tracebacks` and only while the prompt is built, for one
that returns the recorded text of each frame. The package's own code still
decides what to cut. It recognizes library frames by the directories of the
machine it runs on, so for this decision the replay marks the library frames of
the machine the traceback came from.

*The last exception only.* Of a chained traceback, only the last exception is
used, as the package does for a live one.

**Line drift.** Someone may have hit the error on a slightly different version
than `pre_fix_sha`. Retrieval searches with the source around the last project
frame's line number, as it is in the checkout. If the lines have moved, that is
the wrong source, and RAG-on is measured on a query nobody would have sent. So for
each mapped frame, the line of code in the traceback is compared with that line
in the checkout. In the innermost project frame, whose line the query is built
around, a difference is `INVALID` and fails the audit. In any other frame it is
printed as `DRIFT` and fails nothing. The results file records the drift.

If no frame is in the project, or the traceback has no line of code for the
innermost one, there is nothing to compare. The audit then prints an `UNCHECKED`
line, which fails nothing: judge for yourself whether the commit is right.

**The arms.** An arm is one way to put the project's source in the prompt. `--arms`
lists those to run, and the default is `off,a`:

| Arm | The prompt has, besides the traceback |
|---|---|
| `off` | Nothing: no RAG. |
| `a` | What the package retrieves: RAG as shipped. |
| `b1` | The pinned source of the innermost project frame, and nothing retrieved. |
| `b2` | The pinned source of every project frame, and nothing retrieved. |
| `c1` | The pinned source of the innermost project frame, then what the package retrieves. |
| `c2` | The pinned source of every project frame, then what the package retrieves. |

*The first arm listed is the baseline.* Every other arm is judged against it, and
not against the others (see "Judging a replay" below).

*How a pin is chosen* (`real_world/pins.py`). The project frames are those that
are mapped to a file in the checkout, by "Mapping the frames" above. The pin of a
frame is one span of its file:

- the smallest function, method or class around the frame's line, with its
  decorators. For a line in the body of a class but in none of its methods, that is
  the whole class;
- if there is none, or the file is not Python or does not parse, the ten lines
  (`FRAME_CONTEXT_LINES`) on each side of the line, as far as the file has them;
- nothing, if the traceback has no line number for the frame or one that is past
  the end of the file.

`c1` and `b1` pin the innermost project frame. If that one has no usable line, they
pin nothing, and do not take the next frame in its place. `c2` and `b2` pin every
project frame, the innermost first and then outward, and each distinct span once: two
frames in one method give one pin, but a method and its class give two. The text is
read from the checkout and redacted.

*How the prompt of a `c` arm differs from arm a's.* The package builds it, with the
same query, index, `top_k`, prompt budget and chunk format. The harness only changes
the source section: under its one heading the pins come first, then the retrieved chunks in
their order, without those that share a file and a line with a pin, whether or not
that pin fit. The two parts are cut apart from each other, each as the package cuts
a section:

- The pins have an allowance of their own, 6,000 characters (`PIN_MAX_CHARS` in
  `real_world/replay.py`), the heading included. The pins that fit are whole, in
  their order. The one that crosses the limit is cut there, with the package's
  `...(truncated)...`, and later ones are left out.
- The retrieved chunks have the room they have in arm `a`: what the traceback leaves
  of the package's prompt budget. The pins take nothing from it. If none of the
  chunks shares a line with a pin, their text is the same as in arm `a`. If the
  traceback leaves them no room, the pins are still there.

So a `c` arm differs from arm `a` by its pins, and by the retrieved chunks that
overlap with them. With nothing to pin, the prompt is that of arm `a`. Two more
things follow:

- A pin has no label that tells it from a retrieved chunk.
- A dropped chunk is not replaced, so there can be fewer retrieved chunks than in
  arm `a`. A dropped chunk can also be larger than the pin: if retrieval returned a
  whole class and one of its methods is pinned, the rest of the class is lost.
  The room of a dropped chunk goes to those after it, so one that arm `a` cuts can
  be longer here.

If retrieval fails, arm `a` has the traceback alone, as in real use. `c1` and `c2`
keep their pins, and the call's `retrieval` is `null` all the same.

*What a call of a `b` arm does and does not do.* `b1` is `c1` without the index, and
`b2` is `c2` without it:

- It pins the same source as its twin, in the same order, with the same allowance
  (`PIN_MAX_CHARS`), cut in the same way and without a label. The pins are all that
  the source section has.
- It does no retrieval. The package's `retrieve_chunks()` is not called, no query is
  embedded and the index is not read.
- `EXPLAIN_ERRORS_RAG_ENABLED` is true all the same, and so is the call's
  `rag_enabled`, because the middleware only builds the source section then.
- With nothing to pin, its prompt is that of arm `off`.
- Its `retrieval` is always `null`. That is not a retrieval failure, and the counts
  of those leave its calls out.

*No pin with a line of the fix.* The audit reads the source that is indexed, but a
frame can be in a file that is not, such as a migration. So before anything is paid
for, the run looks for the fix's lines in the pins of its arms, by the audit's
rules, and stops with `LEAK in a pin` if it finds one.

**The index.** One per fixture, shared by all arms and built by the package's
`build_index()` from the `.py`, `.html` and `.txt` files under `source_paths`. It is
built or reused in every run, even in one whose arms do not retrieve.
Left out are the files in `index_exclude` and, at any depth, directories with
these names: `test`, `tests`, `locale`, and those the package leaves out by
default (`migrations`, `static`, `media`, `venv`, `.venv`, `env`,
`node_modules`, `.git`). Tests are out because they are the likeliest place for
a fix to be spelled out. Set `index_exclude_dirs` to replace the list, for
example `[]` for a project whose bug is in a migration. A file such as
`tests.py` is not a directory: use `index_exclude`.

An index is kept in `real_world/checkouts/.indexes/` and reused until something
that goes into it changes: the repository, commit, paths, exclusions, embedding
model, or how the package splits or sanitizes the source.

*Cost cap.* Before anything is embedded, the number of files and chunks and an
estimated cost are printed. The chunks are those that `build_index()` stores,
redacted and split. The estimate counts three characters to a token,
which is more tokens than source code usually has, at OpenAI's list price. A model
without a known price is taken to cost as much as the dearest one. Above $0.10
for one index, the run stops unless it was started with `--allow-index-cost`.
With the default model that is 15 MB of source, more than twice Django's own, so
a fixture that reaches it probably lists more in `source_paths` than its project.

**Limits of a replay.**

- The prompt has paths of two machines: the traceback those where it was
  recorded, the retrieved source those of the checkout. In real use they agree.
- The retrieved source is the project's, at one commit. If the error was in a
  site that uses the project, that site's own code is not there.
- If retrieval fails, the package falls back to the traceback alone. Such a
  RAG-on call has `null` for `retrieval`, and the run prints how many there were.
  In arms `c1` and `c2` it still has its pins. A call of `b1` or `b2`, which has
  `null` there too, is not one of them.
- The judge sees no source of a site that uses the project either, and no oracle
  checks its `fix_would_work`.
- "[Previous line repeated N more times]" is kept in the text, but the
  reconstructed traceback has that frame once.
- The package splits long chunks and bounds its requests, so the embeddings API's
  size limits are not a concern for the harness.

**Judging a replay.** Each arm but the baseline is one comparison: `off,a` gives
`a` against `off`, `a,c1,c2` gives `c1` against `a` and `c2` against `a`, and
`c1,b1` gives `b1` against `c1`.
For each fixture and run index, the judge compares the explanation of that arm,
the candidate, with the baseline's. The prompt, the parsing and the draw of
positions are those of the synthetic harness (`evals/judge.py`, and `judge_all`
in `evals/run.py`). A pair in which either call has no explanation is skipped
and counted, as there. `real_world/judging.py` puts together what is particular
to these fixtures.

*What `rag_on` and `rag_off` mean.* The judging code is shared with the
synthetic set and calls the two sides `rag_on` and `rag_off`, in the results
file too. In a comparison, `rag_on` is the candidate and `rag_off` is the
baseline, whether or not they had RAG. In `c1` against `a`, `rag_off` is arm
`a`, which did have it. The `candidate` and `baseline` of each judgment say
which arms they were. The printed summary has the names of the arms, except for
`off,a`.

*The order of the draws.* Which side is explanation A is drawn for each pair, from
one generator that starts from the seed: by comparison in the order of `--arms`,
then by fixture, then by run index. All draws of one comparison come before those of
the next, so `off,a` draws what it drew before there were arms, and adding an arm
at the end of the list does not change the positions in the comparisons before it.

*What the judge sees*, the same for both explanations:

- the traceback, as it was sent to the generator;
- as the known-good facts, `expected_cause` and `expected_fix_locations`. If
  there are two locations, they are joined with "and";
- as the project source, at `pre_fix_sha`:
  - for each expected fix location, the function or class it names, or the whole
    file if it names none;
  - the function that the innermost project frame's line is in. If that line is
    in no function, for example at the top level of a module, the ten lines on
    each side of it;
  - the retrieved context: the chunks whose text was in the prompt of either
    call, pins included.

The first two are the fixed segments, the same in every comparison of a fixture.
The context can differ from one comparison to the next.

Each segment is labelled `path:start-end`. Functions and classes come with their
decorators. A segment that lies within another is not shown a second time. The
source is redacted like everything the package sends to an API. A fixed segment
of more than 8,000 characters (`MAX_SEGMENT_CHARS`) is cut at the end of a line,
and a marker says so. Its label and its recorded span still have the full range, so a
retrieved chunk can overlap with lines the judge was not shown.

*One shared section.* The fixed segments and the context are one section, the
same text for explanation A and explanation B. A section per side would tell the
judge which side had RAG, since the other one would be empty or shorter. So the
judge can use a chunk to check a claim, but cannot tell from the section whose
prompt it was in:

- An added chunk is labelled as a fixed segment is, with its path in the checkout.
- All segments are in the order of their path, then of their first line. Neither
  the order of retrieval nor the side has any influence.
- A chunk that both prompts carried is shown once. If one of them had room for
  more of it, that longer text is shown.
- A chunk that lies within a fixed segment is left out, unless that segment is
  cut. A chunk that only overlaps with one is shown whole.
- The judge is shown only as much of a chunk as the prompt carried. If the prompt
  budget, or the allowance for pins, cut it, it ends with the same marker as a fixed
  segment that is cut, and not with the package's own note, which no fixed segment
  has.

There is no leak check for the added chunks at this point. A retrieved one is
indexed text, and the audit already fails a fixture whose indexed source has a
line of the fix (see "The audit" below). A pin was checked before the run (see
"The arms" above). The check described next is for the fixed segments, which can
be from a file that is not indexed.

*What the judge does not see:*

- `fix.diff`, or a line that it adds. The audit makes sure of that for the source
  that is indexed, but a fix location or a frame can be in a file that is not. So
  before anything is paid for, the run looks for the fix's lines in the fixed
  segments and in `expected_cause`, by the audit's rules, and stops with `LEAK to
  the judge` if it finds one. Lines in `realistic_lines` are let through, and lines
  shorter than 20 characters are not searched for. The remedy is to drop the
  fixture, or to reword `expected_cause` if that is where the line is;
- the URL or the text of the issue or the fix;
- which explanation had RAG, which chunk was in whose prompt, or the fixture's
  group.

*The two groups.* Results are split by the fixture's `fix_in_traceback`:

- `fix_in_traceback`: the traceback names a file the fix is in. Someone who reads
  it has a pointer to the right place.
- `fix_outside_traceback`: it names none of them, so an explanation has to find
  the place in the source or guess it.

These are not groups A and B of the synthetic set, which are about whether the
traceback gives away the cause. Do not compare one with the other.

*The overlap split.* Each comparison is tagged by whether a chunk that the
candidate's retrieval returned has a line in common with a span of the fixed
segments, by the rules in "Results split by overlap" in README.md. The added
chunks do not count: with them, every comparison with retrieval would overlap.
So the tag still says whether RAG found source around the fix or the failing
function. It no longer says whether the judge could check what RAG-on took from
its chunks, since it is shown those either way. Pins do not count either: the
tag is worked out from the call's `retrieval` record alone, which is that of the
package. So it can say `no_overlap` for a `c1` call that had the failing
function pinned, and it counts a returned chunk that was dropped because it
overlapped with a pin. A comparison without a retrieval record, for example
because retrieval failed, is `unknown` and is counted apart. So is every
comparison whose candidate is `b1` or `b2`.

*Provisional, and reported apart.* The judge is not calibrated yet, so no
conclusion rests on these numbers until `judge-calibration-set` in
`docs/roadmap.md` passes. The results file and the summary are the real-world
set's own. They are never merged with those of the synthetic set, whose bugs were
written for the harness.

**The source is read, never executed.** `fetch_source()` in
`real_world/fetch.py` fetches one commit, without history, into the git-ignored
`real_world/checkouts/`. It turns off git hooks, submodules and symbolic links.
Nothing imports the source, runs any of it or puts it on `sys.path`. The
checkouts are outside `real_world/fixtures/`, so an index built from one cannot
contain a fix or a traceback.

**The audit.** `python evals/real_world/audit.py NAME` looks for source that
gives away the answer, the same problem as in "Fixture authoring rules" above.
It first prints the last non-empty line of `traceback.txt`: a scrubbed
traceback can still end in a log line that does not belong to it, so check that
it is the exception. It then scans every file under `source_paths` minus
`index_exclude` and `index_exclude_dirs`:

| Finding | Meaning | Exit code |
|---|---|---|
| `LEAK` | A line contains a line that the fix adds, or the fix commit's hash (seven characters or more). | non-zero |
| `REALISTIC` | A line would be a `LEAK` only because of lines listed in `realistic_lines`. | no effect |
| `HINT` | A line refers to the issue or the fix by number or URL. | no effect |
| `INVALID` | `fix.diff` does not apply to the checkout, a fix location or source path is not in it, a line in `realistic_lines` would make no source line a `LEAK`, or the innermost project frame has drifted (see "Line drift" above). | non-zero |

- Findings that differ only in where they are, if there are more than three,
  are printed once, with the count and the first three places. `--verbose`
  lists every place.
- Added lines shorter than 20 characters are not searched for, and neither are
  lines without a letter or digit. In Django's own source, more than half of
  the lines below that length occur more than once, so a match means nothing.
  Most of the longer ones occur once. Such a line has nothing to accept, so
  listing it is `INVALID`.
- A source line that the fix removes is never a `LEAK`. It is the bug itself,
  or code that the fix only moves or indents.
- The fix commit's hash is always a `LEAK`.
- Last come the `AMBIGUOUS`, `UNCHECKED` and `DRIFT` lines and a summary (see
  "How a replay works" and "Line drift" above). They have no effect on the exit
  code.

**Remedies for a `LEAK`.** Third-party source is never edited. There are three
remedies:

1. **Accept the line as realistic**, by adding it to `realistic_lines`. This is
   for ordinary code that the project has for its own reasons and that the fix
   happens to repeat, such as an import that other modules use or a guard that
   sibling views have. Such code stays in the index: a real project would have
   it, so retrieving it is legitimate grounding and not a leak. Review every
   place first (`--verbose`): the entry
   accepts the line wherever it appears. Do not accept a line that states this
   bug's fix, such as a commented-out correct line or a comment describing the
   bug.
2. **Exclude the file**, by adding it to `index_exclude`. This is for a file
   that states the fix and that the fixture can do without, such as a test, a
   document or a changelog.
3. **Drop the fixture.** This is for a leak that cannot be accepted and is in
   the file the fix is in, because without that file the fixture tests nothing.
