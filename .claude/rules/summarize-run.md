---
paths:
  - "scripts/summarize.py"
  - "scripts/batch.py"
  - "scripts/bulk_batch.py"
  - "scripts/bulk_ingest.py"
  - "scripts/smoke_summary_request.py"
  - "scripts/check_stuck_batches.py"
  - "scripts/fetch_*.py"
  - "scripts/pipeline/**"
  - "scripts/sources/**"
  - "scripts/tests/**"
  - "data/pending-batches/**"
  - ".github/workflows/daily-batch.yml"
---
# A summarize run: pending batches, exit codes, the smoke request

Loaded when a matching file is opened. Index: `CLAUDE.md`, "Pipeline rules".

## Pending batches and meeting ids

`scripts/pipeline/batch_state.py` is auxiliary persistence, not summary logic: it records an in-flight summary batch's id + grouping manifest (with per-thread `input_hash`) to a committed sidecar (`data/pending-batches/{date}.json`) so a timed-out batch resumes on a later run and assembles **without re-grouping** — same input → same request, so it upholds the Summary Layer Invariants in `CLAUDE.md` rather than affecting them. The hash covers the content params only (`max_tokens` is excluded via `HASH_EXCLUDED_PARAMS`): the model is not told the ceiling, and excluding it is what lets a truncated request be re-issued at a higher one. Be precise about what that costs now that sampling cannot be pinned — a re-issue at `SUMMARY_RETRY_MAX_TOKENS` is the same *request* minus the ceiling, not a guaranteed-identical response. Anything that steers generation must stay hashed. **Bump `SCHEMA_VERSION` whenever `compute_input_hash` or the set of params fed to it changes** — pinning `temperature` took it to v3 and removing it again (#51) took it to v4, and adding `output_config` (#169) took it to v5, since each older version's hashes cover a param set ours no longer matches. `test_summary_request_param_set_is_pinned` keys the expected param set off `SCHEMA_VERSION` and keeps the per-version history, so the two are edited in the same place — but it cannot stop someone who edits both rows, so treat it as a prompt, not a fence. That matters because forgetting the bump does not surface as a version error: it surfaces as per-thread `input_hash mismatch — raw/prompt changed`, which sends the investigator to the raw data. Since #59/#61 that mismatch reds the run on the **first** morning (the reason is named in the annotation). Since #65 it is also *held*: no resubmit, no retry spent, and the sidecar is kept so the batch stays rescuable. It is a decision to make, not one to defer: the results expire ~29 days after submission, and since #69 the hold itself ends — past `ABANDON_AGE_DAYS`, **on a run where none of its manifest's meetings are in the raw on disk**, the sidecar is written off as a permanent loss (`abandoned_dates`) and deleted, because by then it is provably uncollectable. So deferring does not preserve the option; it spends it, loudly. (That absence is observed, never inferred from the age: widening `lookback_days` is how a human rescues a held sidecar, and that run re-fetches the raw, so a rescue must not be the thing that triggers the delete. Since #78 Collect also re-fetches the date itself before a write-off, but only for a sidecar that could still be resubmitted — a hash-mismatch hold carries a `blocked` marker, so it is not re-fetched and the write-off still lands on the default lookback. `_reason_not_to_abandon` judges what is on disk, `_refetch_then_reason_not_to_abandon` what a re-fetch brought back, and both fail closed to "keep"; see `--collect-pending` under the exit codes below.) The annotation names the choices; **do not simply `git rm` the sidecar** — outside the lookback window the date is not re-summarized, which converts a recoverable batch into the permanent loss the hold was preventing. The one exception is a date still inside the window: dropping its sidecar in the commit that bumps `SCHEMA_VERSION` makes the next run ask again (#169, 2026-12-02). Check that its raw can still be fetched, and that the date is published afterwards.

`is_current_schema` compares for equality, so a version change is a refusal in **both** directions: merging one while a sidecar is in flight, or reverting one after a sidecar was written, refuses to collect that date's sidecar. Since #65 that refusal is a *hold*, not a hard fail — that date is skipped, its sidecar is left on disk, and every other date still publishes normally. **The landing condition is unchanged despite the softer failure mode**: a held sidecar's batch results still expire in ~29 days, so a version change landed on top of one still ends in permanent loss, just more quietly (no longer a broken `--collect-pending` run to notice it by — since #69 the loss is at least *recorded*, as an `abandoned_dates` error on the morning it becomes provable, but recording a loss is not preventing one). **Land a `SCHEMA_VERSION` change only when `git ls-files data/pending-batches/` is empty.**

**The meetingId is a key of the same kind.** The custom_id, the thread id and a sidecar's manifest are all
derived from it, so it must be unique per meeting *and* a function of that meeting alone — never of what
else was fetched that day (#168: kantei and council ids were `<source>_<date>`, so a date with two press
conferences or three council working groups was refused for duplicate `custom_id`s). kantei takes its
suffix from the page URL, council from the minutes URL; `SourceAdapter.write_output` only adds a hash on a
collision that slips through, as a safety net. Changing an adapter's id scheme re-keys its meetings, so it
has the landing condition above: auto-resume still recognises already-published meetings by their speeches'
`sourceUrl` (`collect_published_speech_urls`), but a sidecar in flight under the old ids cannot match raw.

## `summarize.py` exit codes (a contract split across two files)

| code | meaning | what the daily workflow does |
|---|---|---|
| 0 | ran; may legitimately have produced nothing | continue |
| 1 | crash / usage error | abort the date loop (`set -e`) |
| 3 | **nothing reached the site for this date**, in any of three ways: (a) every meeting asked about produced nothing that became a thread; (b) summary requests went out and the date assembled nothing — (a) and (b) are not exclusive, a fully rejected batch reports both; (c) since #74, the date was **refused before anything was asked at all** — every raw file for it is unreadable, or its existing threads file is, so continuing would have published nothing or republished it short. | record the date, keep going, publish everything, fail the job in the last step |
| 4 | **suspect**: as (a)/(b) above, but only one meeting was asked about and the date already has threads | record separately; fail the job only if **2+ dates** in one run report it |

(c) is why the meaning is "nothing reached the site" and not "the API misbehaved". A refusal spends
no quota and touches no file, so the annotation says so in as many words — the cost of getting this
wrong is an operator hunting an API rejection that never happened, which is the same failure #59 was
about. Note the asymmetry with a *partly* unreadable date: that one publishes what it has and stays
**green**, carrying a warning naming what it went without. Data loss that repairs itself on the next
fetch is not worth a red morning; data that never reaches the site at all is.

`--collect-pending` is the exception: it speaks for many dates in one process, so a single exit
code cannot say which one failed. It reports through `systemic_dates` / `suspect_dates` /
`held_dates` / `abandoned_dates` step outputs plus annotations, and **exits 1 only on a crash**.
A sidecar that needs a human — an older schema, exhausted retries, a hash that no longer
verifies — is *held*: reported, red in the final step, and left on disk, without taking the
morning's publish down with it: a sidecar blocks only its own date (the per-date gate). A hold is bounded for a sidecar this code can still identify, on a
run using the default lookback — not unconditionally: since #69 one gate at the top
of `collect_pending_batches` writes off a sidecar — whatever regime it is held under —
whose current attempt is older than `ABANDON_AGE_DAYS` **and** none of whose manifest meetings
are in the raw on disk this run: the results have expired and there is nothing to rebuild from,
so it is provably uncollectable. (Raw for the *date* is not the test — a kantei file does not
rebuild an NDL batch — and everything `_reason_not_to_abandon` cannot establish means keep. A
sidecar carrying no `date` of its own is judged without one: its filename is a naming
convention, not evidence, so the question becomes whether its manifest's meetings are anywhere
in raw. Such a sidecar is then **held** rather than processed, since every path below the gate
indexes `sidecar["date"]`.) The corollary is the bound's exception, and it is deliberate: a
sidecar the gate cannot judge — unreadable raw or manifest, a date that contradicts its
filename, an uncomputable age, a re-fetch (below) that keeps failing — is held **indefinitely**,
until a person fixes or removes it. Fail-closed costs an unbounded red; the alternative costs
data. A written-off sidecar lands in `abandoned_dates` as a permanent loss. Two things keep that gate from
eating live data: the age is measured from the **latest** attempt, so a sidecar still being
resubmitted keeps resetting it; and raw's absence is **observed**, not inferred from the age —
`lookback_days` accepts up to 365 and widening it is exactly how a human rescues a held sidecar,
so inferring would delete the sidecar in the same job that restored what it needed. An over-age
sidecar whose raw came back is reported as held, not abandoned.

**Since #78 the gate fetches before it deletes.** With the default lookback, raw for an over-age
date is never on disk, so "not on disk" mostly meant "not fetched", not "gone". So when the gate
is about to write off a sidecar that could still be resubmitted (`_could_resubmit`: current
schema, a resubmit left in `HARD_FAIL_RETRIES`, no `blocked` marker other than
`manifest_unverifiable`), Collect re-fetches that one date for the sources its manifest's meetings
came from (`_refetch_raw_for_date` — the daily fetch scripts, run as subprocesses, inside Collect's
own deadline) and judges again on what is on disk afterwards
(`_refetch_then_reason_not_to_abandon`). A fetch that fails, times out or raises is a keep. A
fetch that completes and still finds none of the meetings — or only part of them, so verification
can only ever HOLD — is a write-off. Anything else is kept and rebuilt by the regimes below, which
spends a retry; that is what keeps the bound. A sidecar no rebuild can move (older schema, spent
retries, a human's `blocked` marker such as a hash mismatch) is **not** re-fetched: NDL keeps its
transcripts, so a re-fetch would nearly always succeed and hold it forever. The default-lookback
write-off therefore still lands on those. A rescued batch's raw is gone again by the time it
finishes, so Collect also re-fetches a finished (ended or terminally failed) batch's missing
meetings before assembling it (`_refetch_if_manifest_raw_missing`).

`manifest_unverifiable` (BLOCKED, #78) is the one exception to "a `blocked` marker stops the
re-fetch". It means verifying the manifest against raw *raised* — a damaged manifest, or raw whose
inner shape the builder cannot take (`"speeches": null`) — and both verify call sites go through
`_verify_or_unverifiable` so that a raise is held instead of aborting Collect. A later fetch may
fix the raw, so the check raising is never itself evidence of absence: such a sidecar is
re-fetched every morning without spending a retry and held, red, until it verifies or a person
fixes it. The usual write-offs still apply — resubmits spent, a completed re-fetch that finds none
or only part of its meetings, a meeting list too damaged to name what to fetch.

"Produced nothing that became a thread" covers both a rejected request *and* an answer that could not be
assembled — the outcome that matters is a speech that never reaches the site. It does **not** mean the date is
empty. Report it that way; an operator sent to hunt a 400 that never happened, or to look for threads that
were never lost, has had their morning taken.

**What counts as a meeting the API was asked about.** The pre-check both paths actually gate on is
`askable_request_kinds`, which answers with the *set* — `{"grouping"}`, `{"outcome"}`, both, or
neither — by delegating to the real request builders. (`has_question_for_the_api` is `bool()` of it
and survives as the readable predicate; edit the set-returning one.) A meeting counts as asked when
it sends at least one request — grouping *or* outcome. Both count,
because a date whose only meeting is procedural-with-a-附帯決議 sends just an outcome request:
counting grouping alone would exit 0 with every request rejected.
An outcome failure is still **not** raised — an outcome enriches a pattern-matched result, and a
meeting whose speeches summarised fine must not be failed over a 附帯決議 blurb no reader can see.
It is *counted* instead (`outcome_stats`), and folded into the per-meeting `api_stats` only when
`kinds == {"outcome"}`, i.e. when it is the whole of what that meeting asked. Fold it
unconditionally and a meeting that published threads reads as failed; two of those on one date read
as an outage. `api_stats` counts **meetings**, not requests — keep any new counter honest about that.
A meeting counted that way is also filed as **failed** rather than completed, on both the synchronous
and the batch path: filing it as completed would let the next `--resume` skip the one question it
ever asks, and the failure would drop out of the counters — the same invisibility this closed, one
layer further out.

**Why 4 exists.** A single meeting failing on an already-published date is ordinary breakage, and the 30-day
lookback re-visits published dates every morning — failing on one would fail most mornings, and an alarm that
cries daily gets switched off. But a *total* outage can present as nothing else: NDL adds one late meeting
each to three old dates, every request fails, and every date reports 1-of-1. So the evidence is kept (exit 4)
instead of discarded, and the **workflow** applies the threshold, because it is the only layer that sees every
date in the run. Change the threshold in `daily-batch.yml`'s `SUSPECT_N -ge 2`, not in Python.
That line now lives in the **last** step, not the Summarize step: the per-date gate means
Summarize now only skips the specific dates a sidecar already owns, but it still never sees the
dates Collect reported (only Collect owns those) — so a policy applied there would still be blind
to half its input.

3 exists only because 1 cannot carry this meaning: under the workflow's `set -e` loop a bare 1 is
indistinguishable from a crash, aborts the loop, and skips commit/push — the amplification #52 was about.
An outage must be loud without blocking the publish. **Both halves have to move together**: change
`EXIT_SYSTEMIC_FAILURE` / `EXIT_SUSPECT_FAILURE` in `scripts/summarize.py` and the matching `-eq` tests in
`.github/workflows/daily-batch.yml` in the same commit.
`test_systemic_failure.py::test_the_workflow_tolerates_exactly_these_exit_codes` parses the YAML and fails if
they drift.

## The morning asks the API before it summarizes (#54)

`test_determinism.py` and conftest's fake client know which params we send and which names were
rejected so far. Neither can see the API start refusing one it accepted yesterday, which is what #51
was. So `scripts/smoke_summary_request.py` runs right before Collect: the three builders' params,
unchanged, on a small fictional meeting, one real request each (a few yen per run).

| exit | meaning | run |
|---|---|---|
| 0 | all three accepted | green |
| 5 | at least one 400 | publishes, then **red** |
| 6 | no 400, but a 408/409/429/5xx or a network failure | publishes, green, with a warning |
| anything else | at least one request was not checked (credentials, model id, our own code, the 240s limit) | publishes, then **red** |

- **It never stops the publish.** The smoke step only records the code; `Red the run on a smoke-test
  failure`, second to last, acts on it. Stopping before Summarize (what #54 first proposed) would
  also stop Collect's finished batches from reaching the site, and a fix that bumps `SCHEMA_VERSION`
  needs those sidecars drained first. A red here skips the last step, so the 2+ suspect-date threshold
  is not applied that morning: the dates are still in the run summary, with a line saying how to read
  them, and the other causes are in each step's own annotations.
- **A 400 is not proof of a refused param.** A spend limit set in the Console is a 400 as well. The
  annotation carries the API's message; read it before changing a builder.
- **A param the SDK's `create()` does not declare goes through `extra_body`.** Passed as a keyword,
  `temperature` is a `TypeError` before anything is sent, while a batch carries it to the API.
- **What it cannot see:** a refusal only the Batches endpoint makes, a refused `max_tokens` value the
  builders do not use, and a change between this step and the summaries. The synchronous calls in
  `grouper.py` and `summarizer.py` write their params by hand; `test_smoke_summary_request.py` pins
  the first request of each to the builders'.
