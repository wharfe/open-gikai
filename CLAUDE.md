# OpenGIKAI - Project Instructions for Claude Code

## Project Overview

OpenGIKAI (議会) is a public media project that restructures Japanese parliamentary proceedings into a modern, social-media-like thread format. It supports multiple official sources — NDL (National Diet Library) Diet records, kantei.go.jp Prime Minister press conferences, and government council (審議会) meeting minutes — uses AI to summarize and structure them, and presents them on a static site.

## Tech Stack

- **Frontend**: Next.js 16 (App Router), TypeScript, Tailwind CSS. `output: "export"` — fully static, no server runtime at the root.
- **Deployment**: Root → SSG frontend at `open-gikai.net`, served as Cloudflare Workers static assets (Worker `open-gikai`, built by Workers Builds on every push to main; `wrangler.jsonc`). `apps/mcp/` → dynamic MCP server on Vercel (project `open-gikai-mcp`), deployed by `daily-batch.yml`'s `deploy-mcp`. Cutover record and rollback: `docs/cloudflare-cutover.md` (#102).
- **Data Pipeline**: Python scripts + Claude API
  - Sliding 30-day lookback per run (NDL publishes transcripts with multi-day lag — see `scripts/fetch_ndl.py --lookback-days`).
  - `summarize.py --batch` uses Anthropic's Message Batches API for the summary phase (50% input/output discount).
  - System+user prompt instructions cached with `cache_control: ephemeral` (`scripts/pipeline/prompts.py` + `summarizer.py` / `grouper.py`).
  - `scripts/pipeline/news_ranker.py` (Haiku 4.5) filters Bing News candidates — auxiliary layer only.
  - SourceAdapter abstraction lives in `scripts/sources/`.
- **Data Sources**: NDL Diet Records API (`https://kokkai.ndl.go.jp/api/speech`), kantei.go.jp PM press conferences (`https://www.kantei.go.jp/`), cao.go.jp council meeting minutes (`https://www8.cao.go.jp/kisei-kaikaku/kisei/meeting/meeting.html`)

## Key Design Principles

1. **Political neutrality**: All speeches are processed with the same algorithm. No editorial selection. Prompts and logic are open-sourced for transparency.
2. **Source attribution**: Every summary links back to the original NDL transcript URL.
3. **AI transparency**: All AI-generated summaries are labeled as "Claude AI summary".
4. **Three reading levels**: `easy` (simple), `teen` (standard), `adult` (detailed) — each with specific tone and length rules.

## Summary Style Rules (Critical)

Summaries must express the **content of the speech itself**, not report on it.
- **Bad** (reporting style): "Pointed out that the AI definition is too vague and requested comparison with EU."
- **Good** (direct style): "The AI definition is too vague — recommendation engines could fall under regulation. Show the comparison with EU and impact estimates."

## Summary Layer Invariants (Critical for Neutrality)

The summary pipeline (`scripts/summarize.py` + `scripts/pipeline/grouper.py` + `scripts/pipeline/summarizer.py` + `scripts/pipeline/prompts.py`) is the core of OpenGIKAI's political-neutrality guarantee. The following are **non-negotiable**:

1. **Stateless**: No Memory tool, no carrying state across runs. A speech summarized today must produce the same *prompt* if re-summarized tomorrow on the same model — nothing about a previous run may reach it. (This used to read "the same output". It no longer can: see invariant 2 on why identical output is not something the API lets us pin. Do not resolve the wording back the other way — reading "same output" as a promise is what produced the #47 → #51 loop.)
2. **Deterministic**: no agent loops, no tool calls that branch on intermediate results, and **a fixed
   request shape** — the *set* of params a summary-layer request may carry is pinned, and adding one is a
   deliberate, tested act (`test_determinism.py`'s param allowlist — since #58 it covers the synchronous
   call sites too, and `test_the_sync_and_batch_allowlists_are_one_set` keeps the two lists one set).
   Do not read anything below as loosening that.
   **Same input → same prompt.** That is the content claim, and it is deliberately narrower than it looks:
   the `system` block and the `messages` built from a given meeting are identical every time, because every
   request kind has exactly one message builder (below). It is *not* a claim that two runs put byte-identical
   HTTP bodies on the wire — `max_tokens` differs between the synchronous path and the batch path, and the
   synchronous paths issue a second request at a higher ceiling when the first is truncated. `max_tokens` is
   excluded from `compute_input_hash` for exactly that reason: it cannot change a response that already fit.
   The shape is fixed; one param's *value* varies, and only that one.
   **Send no sampling parameters.** The API rejects a *non-default* `temperature` / `top_p` / `top_k` on
   `claude-sonnet-5` with a 400 (omitting them, or passing the default, is accepted). This project forbids
   them outright anyway, because the failure is not a degraded day but a zero-thread run: #51 — the fix for
   #47 pinned `temperature=0` and took every request on 2026-08-05 to a 400. **Pinning sampling is therefore
   not a lever this project has.** What it does control, and must keep controlling, is: statelessness
   (1 above), one prompt builder per request kind (below), and **`thinking: {"type": "disabled"}` on every
   summary/grouping/outcome request** — Sonnet 5 turns adaptive thinking ON when the param is omitted, which
   both eats the `max_tokens` budget and reintroduces run-to-run variation. Be honest about the residual:
   given the same prompt, run-to-run identity of the *output* is the model's behavior, not something the API
   lets us pin any more.
   Every request goes through one of three builders — `grouper.build_grouping_request` /
   `build_outcome_request` and `summarizer.build_summary_request` — and the synchronous paths reuse the same
   message builders, so the daily run and a manual recovery run send byte-identical prompts. Build a request
   by hand and that guarantee is gone. `scripts/tests/test_determinism.py` guards both halves: it calls the
   builders for real values, and separately AST-sweeps every summary-layer module for a hand-rolled request
   that bypassed them. The recurring failure is a sibling script drifting from the rule, so it also *imports*
   `batch.py` / `bulk_batch.py` — they had been dead on import for months while a source-reading test
   reported them compliant. Since #137 `scripts/tests/test_batch_requests.py` also drives both scripts' `run`
   up to each phase's submit against conftest's fake client, whose `batches.create` refuses any param outside
   the allowlist (and, since #168, duplicate `custom_id`s, as the API does) — the AST sweep cannot follow a param added to a builder's output after the call
   (`req["params"]["temperature"] = 0`), the wire check can.
3. **Prompt-only behavior**: All summarization rules live in `prompts.py` and are open-source. No retrieval-augmented prompts, no examples sourced from prior runs.
4. **No conversational UI inside OpenGIKAI's domain**: Chat answers are non-deterministic and break the "Claude AI summary" transparency label. External MCP server (separate Vercel project) is fine because clients bring their own LLM and we expose only deterministic JSON.

### What IS allowed
Auxiliary information layers (news enrichment, members extraction, sitemap generation, OGP image generation, ministry hub pages, lex-diff cross-links) may use LLM/agent patterns. They affect *which* context surfaces alongside a thread, not *what* a speech says. Example: `scripts/pipeline/news_ranker.py` uses Claude with temperature=0 and prompt caching to filter Bing News candidates — that is auxiliary, not summary. (It may keep `temperature=0` because it runs on Haiku 4.5, which still accepts sampling params; the summary layer may not, because it runs on Claude 5 — see invariant 2. Do not copy either setting across that line without checking the model. Since anthropic 1.x the SDK's `create()` no longer takes `temperature` as a keyword, so the ranker sends it via `extra_body` — `scripts/tests/test_news_ranker.py` drives that call through the real SDK, because the fake client the other tests use accepts any keyword (#80).)

`src/lib/ministry.mjs` is a related auxiliary module: it deterministically maps a government-witness (政府参考人) member to a ministry from their `role` string (no LLM), powering the `/gov` hub pages, member-page breadcrumbs, sitemap-gov, and IndexNow. It is **plain ESM (+ `ministry.d.mts`)** rather than TS so the node-run build scripts (`scripts/generate-sitemap.mjs`, `scripts/notify-indexnow.mjs`) can import it — the repo has no tsx/ts-node. Politicians are excluded inside its API (m_-prefixed IDs only + political-title blocklist; `rank` is NOT used — it misclassifies bureaucrats). `data/lexdiff-mapping.json` (outbound law cross-links, consumed by `summarize.py`) is similarly auxiliary.

`scripts/pipeline/jsonio.py` holds `write_json_atomic`, and **every Python writer of a JSON file
this repo commits or re-reads goes through it** (#57/#72). `json.dump` serializes incrementally, so
a job killed mid-write or a full disk leaves a truncated document that IS the file from then on.
That one cause used to detonate in two unrelated places: a truncated `data/threads/{date}.json`
was named-and-skipped by the publish chain (so the run stayed green and committed it) and then
killed the Vercel build in `JSON.parse`; a truncated `data/raw/*.json` aborted `--collect-pending`
under `set -e` and stopped the morning's publish. Writes go to a temp file **in the same
directory** (`os.replace` is only atomic within one filesystem), fsync the file, rename, then fsync
the directory — nothing is replaced until serialization has fully succeeded, and the rename itself
is durable rather than just the bytes it points at. Its `indent=2` / `ensure_ascii=False` defaults
match the writers it replaced on purpose: changing either rewrites every committed data file on
the next run. Readers are guarded too, but that only decides how well the pipeline survives
corruption — this decides whether it creates any.

Read the scope of that rule literally, because two writers sit outside it and neither is an
oversight you should "fix" by widening the sentence. **`scripts/validate-data.mjs`** (under `--fix`)
and **`scripts/enrich-members.mjs`** both rewrite the committed `data/members.json` — the two run
back-to-back in `daily-batch.yml`, ahead of `git add data/members.json` — so the JS side needs the
same temp→fsync→rename→fsync-dir shape the Python side has. That shape lives in one place, not two:
`scripts/lib/jsonio.mjs` exports `writeJsonAtomic`, and both writers import it, because the repo has
no tsx/ts-node and node cannot import the Python one — the duplication is JS-vs-Python, not
writer-vs-writer. `test_jsonio.py::test_the_js_half_of_the_rule_holds_too` pins it, and pins the
helper's body (the actual steps), not a call-site string — the previous version asserted on the call
site, so it kept passing after the steps moved out of `validate-data.mjs` and into the shared file,
and it checks both callers now. The AST fence walks only `scripts/**.py`, so this is what makes the
JS half checkable at all. **`apps/mcp/scripts/copy-data.mjs`** solves the same
problem with a different mechanism, because it copies a directory rather than writing a file (#73):
it stages into `apps/mcp/.data-staging-<pid>/`, verifies the staged copy, and only then swaps — old
aside into `.data-retired-<pid>/`, staged in, old removed. It also writes a `.bundle-manifest.json`
**inside** the bundle recording every file's size, and the "already bundled, skip the copy" path
(the CLI-deploy case, where there is no source to copy from) verifies against it instead of testing
that the entries exist. Existence was the whole check before, and a wrecked directory passes it.

The verification is four checks, and **which one catches what is the whole design** — none of them
subsumes another, so do not collapse them:

- **per-file sizes** see a copy that was cut short, which a count or a total cannot. Not hashes: the
  copy either arrives or does not, so hashing buys nothing here.
- **`JSON.parse` of every file, plus its top-level shape** sees a file that was *already* malformed
  when it was bundled. Sizes structurally cannot: the manifest is generated **from the copy**, so a
  short source file is recorded as short and matches itself forever after. Shape is checked for the
  same reason `_as_list_of_dicts` exists on the Python side — a thread file that parses to `{}` does
  not throw at request time, `loadThreads` just skips it, so it is zero threads under a green build
  rather than a loud failure. ~60MB parses in well under a second.
- **coverage against `INCLUDE`** sees an entry that never arrived at all — `threads/` missing
  outright. This is the one that must not be dropped when the manifest looks sufficient: a
  self-describing record agrees with itself about a bundle that never held `threads/`, so both the
  required set and each entry's expected shape (`ENTRY_KIND`) have to come from *outside* the thing
  being verified. The old `INCLUDE.every(existsSync)` had that property and a manifest alone does
  not; losing it silently is a green deploy serving zero threads.
- **unrecorded files the runtime would open** are a *failure*, not a warning: one the manifest never
  described is either content nothing vouched for or a fatal parse at request time. "Would open" is
  the load-bearing part, and the predicate is copied from `loadThreads` deliberately — `.json` and
  not `.progress.json`, inside an INCLUDE entry. Widen it and a stray `.DS_Store` breaks every CLI
  deploy; narrow it and the check stops covering what the runtime reads. Everything else is weight,
  and failing over it would turn a harmless leftover into a broken deploy. (A symlink **at any
  depth** is rejected for the neighbouring reason: it resolves, and sizes and parses fine, on the
  machine that built it — and contains nothing on Vercel.)

The same `verifyBundle` runs on both the staged copy (before the swap) and a reused bundle (the
CLI-deploy path), so the two cannot drift.

The swap's failure modes are handled in the order that keeps a complete copy existing at all times.
`.data-retired-<pid>/` is removed **only after** the replacement is actually in place — an
unconditional cleanup deletes the last good bundle in the one case that matters, where the install
rename fails *and* the rollback fails too, and that error names the directory the data is sitting
in. A SIGKILL in the one-rename-wide window between "old moved aside" and "new moved in" leaves the
previous bundle whole but not where anything looks for it, so the **next run restores it** from a
retired copy that verifies, before it decides anything else. That restore is why the sweep of
leftovers runs above the source check rather than at the top of the copy path — the source-less
path exits early, and it is the path where the rescue is the only thing standing between a mid-swap
kill and a failed deploy. Two retired copies that both verify is the one case it **refuses** rather
than guesses: a manifest records what a bundle holds, not when, so picking by directory order ships
the older one under a green build. A staging area is never rescued however complete it looks —
nothing ever decided it was good. Leftovers are swept **only for pids that are no longer running**:
a concurrent prebuild in the same working directory owns its staging area, and one of the moments
to delete it is right after it moved the good bundle aside. (That reads pids in our own namespace;
a shared bind mount written from two containers would need a different ownership marker.) `.gitignore` keeps these out of commits
but **not** out of a Vercel CLI upload, which carries the equally-ignored `apps/mcp/data/` — the
sweep, not the ignore rule, is what collects them.

`scripts/tests/test_mcp_bundle.py` drives the real script in a fake repo tree, including the
double-rename failure (injected by patching `fs.renameSync`).

On the read side the rule is that **unreadable is not absent**: `raw_unreadable` is its own HOLD
reason, because folding it into `raw_missing` would let a truncated file satisfy the abandon gate's
"nothing left to rebuild from" and delete a batch whose raw is sitting right there. The failure
carries the offending filename out with it (`RawUnreadable`) rather than being reconstructed by a
second pass — a re-read cannot see a file that is valid JSON of the wrong shape, and misreports a
transient error as a shape error. `src/lib/data.ts` and `apps/mcp/src/lib/data.ts` stay *fatal* on a
corrupt file (skipping would drop a whole date from the site under a green build) but now name the
file in the error.

Since #74 every reader **in `summarize.py`** is guarded, and **each one answers differently on
purpose** — the answer follows from what is lost, not from a house style, so do not "unify" them:

| reader | corrupt file costs | answer |
|---|---|---|
| pending sidecar (`bs.load_sidecar`, in `--collect-pending`) | that one date's in-flight batch, until the file is repaired (it is committed) | **hold** (`sidecar_unreadable`) — file untouched, never abandoned, every other date still collected |
| cross-date links (`load_threads_from_other_dates`) | *this date's* links only — but the same file is fatal to the site build, and its own date is re-summarised only while inside the lookback window | skip + one aggregated warning that says so |
| first-run raw (`load_raw_meetings_for_date`) | one source's meetings, re-fetched next run (raw is gitignored, 30-day lookback) | skip + warning; **exit 3** only if the date then has no meetings at all |
| existing threads file, first-run resume | the only copy of that date's published work | refuse the date (**exit 3**) before any API call; file untouched |
| existing threads file, Collect's append (`ThreadsFileUnreadable`) | the same, plus the just-assembled threads | **hold** — the sidecar is kept, so a later run re-collects the same results |
| resume seed (`collect_processed_meeting_ids`) | nothing — it only *reseeds* what the row above then re-reads | warn + assume nothing is done; the refusal above is what decides |
| progress file (`load_progress`) | nothing durable: `*.progress.json` is gitignored and re-derived from the threads file | warn + treat as missing |
| lex-diff mapping (`_get_lexdiff_map`) | outbound law cross-links, an auxiliary layer | log + publish without the links |

The last three are the ones that make the sentence above true, and two of them were found only
because a test for the row above them failed: `collect_processed_meeting_ids` runs *before*
first-run resume reads the same file, so an unguarded shape there front-ran the refusal and turned
its exit 3 into an exit 1. **A guard that a second reader can reach the file ahead of is not a
guard** — when adding one, check what else opens the same path earlier in the call.

The claim stops at `summarize.py` on purpose, because it is checkable there and not elsewhere:
`scripts/validate-data.mjs` still reads `data/members.json` bare, and `scripts/enrich-news.py`
reads `data/threads/{date}.json` bare — it never opens `members.json` — which is harmless only
because `daily-batch.yml` runs it with `|| true` (which exists so that a failed news fetch cannot
stop the publish).
`scripts/enrich-members.mjs` is guarded — it catches the parse failure and the non-object shape,
names the file in the message, and exits 1 — but its guard is outside `summarize.py` and outside
the Python AST fence, so it is not what the claim above is checking. Neither members.json reader sits
immediately before the commit step any more: `Generate feeds and sitemaps` and `Compute new-thread
metrics` now run between `Enrich member links` and `Commit and push data`. All three are outside
this file and outside the Python AST fence.

"Guarded" here means shape as well as parse: `_as_list_of_dicts` runs *inside* each reader's
`try`, and raises `TypeError` precisely because that is already in `_RAW_READ_ERRORS`, so a
hand-edited file that parses into the wrong shape gets the same verdict as a truncated one. Without
it the failure escapes every guard and lands later — `[].extend("none")` appends four characters,
`list(some_dict)` appends its KEYS — as an `AttributeError` in `link_threads` or the grouper, i.e.
exit 1 and no publish, which is the outcome all of this exists to prevent.

That last row depends on an ordering that already existed: `_append_threads_to_date_file` runs
*before* `delete_sidecar`, which is why a failed append leaves the batch collectable. Do not move the
delete earlier. And note the deliberate asymmetry with `_load_meetings_for_date`, which raises
`RawUnreadable` for the same files the first-run path skips: on the resume path "no meetings" is
evidence the abandon gate deletes on, so a skip there would authorize a delete it never proved.

#57's option (b) — keeping a corrupt file out of the commit — is implemented as of #75, and it is
worth knowing exactly how little that buys, because the obvious reading of it is wrong.
`scripts/check_committable_json.py` prints one `path <TAB> verdict <TAB> reason` line per staged
data file it cannot read (or that parses to the wrong top-level type), and the commit step keeps
those paths out of its `git add` via `:(exclude)` pathspecs.

**Excluded from the add, never unstaged after it.** One of the reasons a file is reported is that it
could not be *opened*, and `git add` on a directory containing one of those exits 128 having staged
**nothing** — not its healthy siblings either. Add-then-reset therefore dies under the workflow's
`bash -e` before the commit, i.e. one bad file stops the morning, for precisely the input the check
exists to survive. `test_committable_json.py` runs the step's own shell against a scratch repo to
pin this; reverting the order fails it with the real `fatal: adding files failed`.

**The verdict is the honest part.** Excluding a path only *rescues* anything when the committed copy
is readable (`head_ok`). For the causes #75 names — a hand edit, a bad merge — the corrupt file is
already in `HEAD` when CI checks out, so excluding it leaves that same blob committed and the
production build broken (`head_broken`); `git checkout HEAD -- <file>` restores the corruption
rather than fixing it. For a `data/threads/*.json` file the reason then names the newest
first-parent commit whose copy still parses and the `git checkout <sha> -- <file>` that restores
it (#77) — a **suggestion only**: an automatic restore can conflict with a concurrent hand fix and
lose the whole data commit in the push rebase (#82), or republish a thread a human withdrew on
purpose, while not restoring costs only a stale date (since #102 the last good deploy keeps
serving). A new file is `not_in_head` (that path is absent, not stale), and anything
the checker cannot establish is `head_unknown` and promises nothing. So the reach is narrow: the
case it genuinely prevents is a file *this run* damaged, which (c) already makes unlikely. Do not
restate it as "a corrupt file can no longer be committed".

The checker exits 0 even having found something (a non-zero exit would abort the commit step and
publish nothing). A non-zero exit therefore means the *checker* broke, which is reported as
`broken_json_check_failed` and reds the run in the last step — publishing continues, but "nobody
looked" never passes silently. `data/members.json` is unreachable for a syntax error today because an earlier step dies on it
first (deliberately); it is kept because `HEAD`-side corruption is still its to see. (`data/pending-batches/*.json`
was the second such path until #76 made Collect hold an unreadable sidecar instead of dying on it.) An entry's presence is not a claim of protection.

`scripts/pipeline/batch_state.py` is auxiliary persistence, not summary logic: it records an in-flight summary batch's id + grouping manifest (with per-thread `input_hash`) to a committed sidecar (`data/pending-batches/{date}.json`) so a timed-out batch resumes on a later run and assembles **without re-grouping** — same input → same request, so it upholds the invariants above rather than affecting them. The hash covers the content params only (`max_tokens` is excluded via `HASH_EXCLUDED_PARAMS`): the model is not told the ceiling, and excluding it is what lets a truncated request be re-issued at a higher one. Be precise about what that costs now that sampling cannot be pinned — a re-issue at `SUMMARY_RETRY_MAX_TOKENS` is the same *request* minus the ceiling, not a guaranteed-identical response. Anything that steers generation must stay hashed. **Bump `SCHEMA_VERSION` whenever `compute_input_hash` or the set of params fed to it changes** — pinning `temperature` took it to v3 and removing it again (#51) took it to v4, since each older version's hashes cover a param set ours no longer matches. `test_summary_request_param_set_is_pinned` keys the expected param set off `SCHEMA_VERSION` and keeps the per-version history, so the two are edited in the same place — but it cannot stop someone who edits both rows, so treat it as a prompt, not a fence. That matters because forgetting the bump does not surface as a version error: it surfaces as per-thread `input_hash mismatch — raw/prompt changed`, which sends the investigator to the raw data. Since #59/#61 that mismatch reds the run on the **first** morning (the reason is named in the annotation). Since #65 it is also *held*: no resubmit, no retry spent, and the sidecar is kept so the batch stays rescuable. It is a decision to make, not one to defer: the results expire ~29 days after submission, and since #69 the hold itself ends — past `ABANDON_AGE_DAYS`, **on a run where none of its manifest's meetings are in the raw on disk**, the sidecar is written off as a permanent loss (`abandoned_dates`) and deleted, because by then it is provably uncollectable. So deferring does not preserve the option; it spends it, loudly. (That absence is observed, never inferred from the age: widening `lookback_days` is how a human rescues a held sidecar, and that run re-fetches the raw, so a rescue must not be the thing that triggers the delete. Since #78 Collect also re-fetches the date itself before a write-off, but only for a sidecar that could still be resubmitted — a hash-mismatch hold carries a `blocked` marker, so it is not re-fetched and the write-off still lands on the default lookback. `_reason_not_to_abandon` judges what is on disk, `_refetch_then_reason_not_to_abandon` what a re-fetch brought back, and both fail closed to "keep"; see the `--collect-pending` section below.) The annotation names the choices; **do not simply `git rm` the sidecar** — outside the lookback window the date is not re-summarized, which converts a recoverable batch into the permanent loss the hold was preventing.

`is_current_schema` compares for equality, so a version change is a refusal in **both** directions: merging one while a sidecar is in flight, or reverting one after a sidecar was written, refuses to collect that date's sidecar. Since #65 that refusal is a *hold*, not a hard fail — that date is skipped, its sidecar is left on disk, and every other date still publishes normally. **The landing condition is unchanged despite the softer failure mode**: a held sidecar's batch results still expire in ~29 days, so a version change landed on top of one still ends in permanent loss, just more quietly (no longer a broken `--collect-pending` run to notice it by — since #69 the loss is at least *recorded*, as an `abandoned_dates` error on the morning it becomes provable, but recording a loss is not preventing one). **Land a `SCHEMA_VERSION` change only when `git ls-files data/pending-batches/` is empty.**

**The meetingId is a key of the same kind.** The custom_id, the thread id and a sidecar's manifest are all
derived from it, so it must be unique per meeting *and* a function of that meeting alone — never of what
else was fetched that day (#168: kantei and council ids were `<source>_<date>`, so a date with two press
conferences or three council working groups was refused for duplicate `custom_id`s). kantei takes its
suffix from the page URL, council from the minutes URL; `SourceAdapter.write_output` only adds a hash on a
collision that slips through, as a safety net. Changing an adapter's id scheme re-keys its meetings, so it
has the landing condition above: auto-resume still recognises already-published meetings by their speeches'
`sourceUrl` (`collect_published_speech_urls`), but a sidecar in flight under the old ids cannot match raw.

When adding any new Claude-using script, ask yourself: **does this change what a speech is summarized to say?** If yes → must obey the invariants above. If no → reasonable freedom (still keep it deterministic where practical).

## Development Commands

```bash
# --- Frontend (repo root) ---
npm install
npm run dev      # localhost:3000
npm run build    # static export → out/
npm run lint

# --- MCP server (apps/mcp) ---
cd apps/mcp
npm install
npm run dev      # localhost:3100
npm run build    # prebuild script copies data/ from repo root

# --- Data pipeline (Python) ---
# Daily-batch.yml runs these in sequence each morning. To replay locally:
python scripts/fetch_ndl.py --lookback-days 30
python scripts/summarize.py --date YYYY-MM-DD --batch
python scripts/enrich-news.py --date YYYY-MM-DD --rank-with-claude

# Is the deployed MCP server serving what this checkout has committed? (#85)
# Read-only; safe to run any time. Four outcomes, and only ONE of them is
# "stale": it matches (0); it answered and disagrees, naming the dates (1); it
# never gave a readable answer (1); or the committed side could not be read, so
# there was nothing to compare against (1). The last two say nothing about
# staleness and say so — do not read a red here as "the server is old".
python scripts/check_mcp_freshness.py --attempts 1
```

### `summarize.py` exit codes (a contract split across two files)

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
morning's publish down with it. That changed in #65: exit 1 used to be justified by "a sidecar
skips Summarize for every date anyway, so a green run would process nothing", and the per-date
gate removed that premise. A hold is bounded for a sidecar this code can still identify, on a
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
it sends at least one request — grouping *or* outcome. Since #60 that is
literal; before it, the pre-check looked at grouping only, as a workaround for
`extract_meeting_outcome` swallowing its own failures silently. The hole that closed: a date whose
only meeting is procedural-with-a-附帯決議 sends just an outcome request, so every request could be
rejected all morning and the run exited 0 with `attempted == 0`.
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

### The morning asks the API before it summarizes (#54)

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

### The final push is the publish (#82)

The commit step's `git push` is the only thing that makes a run's work exist. The runner is
ephemeral, so a commit that is not pushed is destroyed with it (since #149 the steps after a failed
push try to save its paid work as an artifact; see the next section) — and `AHEAD` is measured against the
`origin/<branch>` **this checkout fetched**, which stays true while the real remote moves on. Any
other push during the ~1h run therefore made the push non-fast-forward and killed the step under
`bash -e`. That is not hypothetical: on 2026-08-23 a hand push during a recovery run cost 236
assembled threads their commit, with every other step green. So the push **rebases and retries**:
one plain push, then up to three rebase-and-retry attempts.

Five properties of that loop are contracts, not style, and the first four were learned by getting them wrong:

- **Rebase, never merge or force.** `--force-with-lease` would delete the other push. A merge is
  worse than it looks: the stalled-pipeline check further down the same workflow reads
  `git log -n 40`, keeps only subjects matching `^data: daily-batch run `, and counts the leading
  `(+0 threads)` ones out of the first 10. A merge commit does not match that grep, so it is not
  miscounted — it consumes one of the **40** slots the 10 are drawn from, and data commits already
  share that window with `chore(pipeline)` ones. Enough of them and the counter silently has fewer
  than 10 runs to look at, which is under-counting in a check whose whole job is to notice a long
  quiet streak. `test_push_race.py::test_the_retry_is_a_rebase_and_not_a_merge` is what keeps the
  two in agreement — **if you change one, you are changing the other.**
- **Every iteration reaches the push.** The budget is counted in *pushes*. The first version pushed
  first and rebased after, so the third rejection bought a rebase nothing ever pushed — the branch
  ended correctly replayed onto origin, one `git push` from published, and the step exited 1 and
  threw it away. Any `continue` above the push re-creates that, quietly.
- **`--autostash`, and clean up after it.** #75 deliberately leaves an unreadable file unstaged, so
  the tree is dirty at push time by design. When re-applying that autostash conflicts, `git pull
  --rebase --autostash` still exits **0** — the rebase finished, the stash is kept, and an
  **unmerged index** is left behind, which makes every *later* `git pull` refuse outright. Carrying
  it spends the rest of the budget on a state that cannot resolve itself, so it is cleared.
- **The remote must still contain what this run saw (#84).** Everything above assumes the remote
  only moves forward. Reset it to an ancestor mid-run (to remove a commit on purpose) and the plain
  push is an ordinary fast-forward that puts the removed commit back; delete the branch and the push
  re-creates it. With a new commit on top of the reset tip the retry does **not** replay the
  removed commit — `git pull --rebase` drops it via fork-point — but it publishes this run onto that
  history under a green run; do not describe that case as "the commit comes back". So before every
  rebase and every push, the step fetches the tip and requires it to contain `BASELINE`: the newest
  `origin/<branch>` this run observed: the newer of `RUN_START_OID` (the tip the step right after
  checkout verified) and the tracking ref (moved forward by its own early sidecar pushes), then
  every tip a check has since verified and every tip a retry's `git pull` rebased onto (the rebase
  takes those commits in, and removing one of them later must not pass). Those four are every
  place the job reads the remote, except the early sidecar push's check (below, and why) — a new one
  must feed `BASELINE` too. Neither of the first two containing the other stops the step.
  Checking against the checkout tip alone would let a reset that removes only a sidecar commit,
  or a tip seen ahead at the start, through. If not contained, or `git ls-remote --exit-code` returns 2 (branch gone),
  or the ancestry check cannot answer, it exits 1 and restores nothing. The check returns or exits
  — never `continue`s — so the second property still holds. The fetch is
  `+refs/heads/<b>:refs/daily-batch/remote-tip` with `--refmap=`: without `+` a later check cannot
  move its own ref backwards, fails, and pushes anyway; without `--refmap=` it also updates
  `origin/<branch>`, which `git pull --rebase` uses as its fork-point input. A fetch that fails
  for any other reason only **warns and pushes**: stopping would turn a network failure into a lost
  day (and break the 4-push bound `test_a_fetch_failure_is_not_reported_as_a_conflict` pins). The
  cost is real: if only the fetch fails and the push succeeds, the run publishes onto a reset
  branch and stays green. The record step applies the same check once at the start, because
  checkout fetches `github.sha` — the branch as it was when the run was *queued* — so a reset made
  before the run started stops it before any paid work (when that fetch succeeds; if it fails, the
  run warns and the later checks remain). What none of this covers: the
  window between the last check and the push stays open (closing it needs `--force-with-lease`).
- **A rebased tree is validated before it is pushed (#83).** It is their push plus this run's
  commits, and both can be fine alone. After every successful pull the step exports `HEAD` (the
  commit, not the dirty working tree) and runs `validate-data.mjs` on it without `--fix`; if that
  fails, it runs the same validator on origin's tip and compares, because main can carry errors of
  its own (on 2026-12-13 it did: an unstyled tension, exit 1 every time).

  | on `HEAD`, and not on origin's tip | the step |
  |---|---|
  | a thread file that is unreadable or not an array; or the validator stops part-way, earlier than it does on origin's tip | **refuses**, exit 1 |
  | any other error (a missing member, an unstyled tension) | pushes with an `::error::`; the run stays **green** |
  | nothing new; or either side could not be validated or compared | pushes with a `::warning::` |

  The errors it pushes do not stop the site: the build adds missing members (until then the MCP
  server returns `member: null` for them) and an unstyled tension has a fallback. The refusal is
  slightly wider than "stops the site": it does not look at why the validator stopped, so a broken
  `data/status.json`, which the build rebuilds, refuses too. Before refusing, the
  step moves the local branch back to the commit from before the rebase, because the rescue step
  reads the branch tip and could not read a file the rebase broke (one this run's own commit
  already broke is still not saved). It finds that commit in
  the branch's reflog; `ORIG_HEAD` is overwritten when the autostash fails to re-apply. The
  comparison reads the validator's wording, so rewording its thread-file errors, section headers or summary line
  means changing the step too (`test_rebased_tree.py` goes red). It validates a retry only, never
  the first push, and does not see `data/*.json` files the validator does not read.

A rebase that stops part-way is *not* retried: it means something hand-edited the same generated
file, which is a decision. Neither is a remote that no longer contains `BASELINE`, nor a rebased tree
the validation refuses (both above). Everything
else — a fetch that timed out, expired credentials — is retried, and the annotations deliberately **name no cause they did not establish**,
for the same reason the exit-3 contract above does.

**The early sidecar push obeys the same rule (#148).** `summarize.py`'s `_early_push_refusal` is
the Python half of `check_remote_contains_baseline`: the newer of `RUN_START_OID` and the tracking
ref, the same fetch, the same verdicts, so **change the two together**. When it refuses, the sidecar
stays committed locally under an `::error::` and batch collection carries on; the final push then
decides again. It checks only when `RUN_START_OID` is set (the record step sets it or stops the
run), so `--ci-commit` by hand pushes unchecked. It is the one place that reads the remote and does
**not** feed `BASELINE`, on purpose: a commit someone else pushed mid-run is not in this run's HEAD,
so no push can restore it, and remembering it would lose the day whenever its author amends it. A
failed fetch still pushes, as in the final push, even after an earlier call in the same run had
found a rewind.

### Restoring an unpushed daily-batch run

When the commit step fails or is cancelled, `scripts/rescue_unpushed.sh save` writes what this run
committed into an artifact, `unpushed-commits-<run id>-<attempt>`, kept 30 days (batch results
expire after ~29). A notice and the run summary name it **only if the upload succeeded**, and
say INCOMPLETE if saving failed part-way. Nothing restores it automatically: whether the remote's history is intended is the decision the push
refused to take.

| saved | not saved |
|---|---|
| threads whose ids this run added, in full | threads already in `RUN_START_OID`, and other people's commits |
| the sidecar of each batch it submitted and had not collected | sidecars it collected (their results are the threads) or only marked held |
| the `members.json` entry of everyone who speaks in those threads, whichever commit registered them | sitemap, feed, `status.json` (regenerate them); news and links added to older threads |
| `MANIFEST.txt`: its commits, thread ids, unreadable files | work not committed yet, or a job that stopped before the commit step |

It is data, not a bundle or patches, on purpose. After a reset `origin/main..HEAD` needs the removed
commit to apply, and a patch or a whole file carries that commit's content into an artifact that
anyone signed in to GitHub can download. `relatedThreads` is trimmed for the same reason: a link
carries the other thread's topic.

Two things can still bring a removed commit's content along, so look at the artifact before restoring
when the reset was made to take content down. When this run resubmitted a batch that was already
pending, its sidecar is saved whole, with the grouping it started from: without it the paid results
cannot be collected. And this run's commits are told from others by the committer's email, so an
earlier run's commit would pass as its own; runs are serialized and start from a verified tip, so
that takes a failed fetch at the start and that commit being removed mid-run.

One loss stays silent: if an early-pushed sidecar is the only thing a reset removed and the run has
nothing else to push, the commit step takes "Nothing to push", the run is green and nothing is saved.

To restore, before the next daily run (21:00 UTC) if possible — that run re-summarizes, and pays
again for, any meeting it finds neither published nor pending:

1. Decide whether main's history is what you want. If this run's output should stay off the site, stop here.
   If the step refused the rebased tree (#83), its output names the file or shows where the validator
   stopped: the two sides were combined there, so check that file again after step 2.
2. On a new branch from an up-to-date main:
   ```bash
   gh run download <run id> -n unpushed-commits-<run id>-<attempt> -D /tmp/unpushed
   bash scripts/rescue_unpushed.sh apply /tmp/unpushed
   ```
   It only writes files, and adds only what main lacks (a sidecar on main is replaced only when this
   run resubmitted that same batch). Collect appends without comparing ids, so a meeting main already
   has, or that a sidecar on main still holds, is skipped and named. Exit 1 means a date could not be
   restored because one of its files is unreadable; the rest were. Fix that file and run it again.
   If main was reset to before the script existed, take it from a commit that has it first:
   `git checkout <commit> -- scripts/rescue_unpushed.sh scripts/pipeline/jsonio.py`.
3. Read the skipped lines. For "still holds its meeting", check after the next run that it was
   published. If it was not (the batch expired or is held), `git rm` that sidecar and apply again
   while the artifact exists, but **only if apply said "every meeting it holds is in this artifact"**:
   removing one that holds others loses their paid results.
4. Read `git diff`, then regenerate and check:
   ```bash
   node scripts/validate-data.mjs --fix && node scripts/enrich-members.mjs
   node scripts/generate-feeds.js && node scripts/generate-sitemap.mjs
   python scripts/check_committable_json.py
   ```
5. Commit `data/` and `public/`, and push.

`scripts/tests/test_run_rescue.py` runs the workflow's own steps against a reset remote and restores
into a fresh clone from the saved files alone.

## Project Structure

```
/                     Project root (frontend SSG project — `output: "export"`)
├── CLAUDE.md         This file
├── src/              Source code (Next.js App Router)
│   ├── app/          Pages and layouts (incl. /m member pages, /gov ministry hubs)
│   ├── components/   React components
│   ├── lib/          Utilities and data fetching (incl. ministry.mjs — see below)
│   └── types/        TypeScript type definitions
├── apps/
│   └── mcp/          MCP server (Vercel project, dynamic Node runtime)
├── scripts/          Python batch processing scripts
│   └── sources/      Source adapters (NDL, kantei, council, etc.)
├── tools/
│   └── vercel-cli/   Locked Vercel CLI that `deploy-mcp` runs (package.json + lockfile only)
├── data/             Generated JSON data (consumed by both frontend SSG and MCP server)
└── public/           Static assets
```

The repo deploys to **two hosts**:

- Root → frontend SSG (open-gikai.net). `next.config.ts` sets `output: "export"`;
  Cloudflare Workers Builds runs `npm run build` plus
  `scripts/write_deploy_manifest.py` (writes `out/__deployment.json`) and
  `wrangler deploy` uploads `out/` as static assets. Pushes that touch only
  `data/pending-batches/` are skipped by the build watch paths. Build/deploy
  commands and variables live in the Cloudflare dashboard — the table in
  `docs/cloudflare-cutover.md` is their record. Moved off Vercel in #102.
- `apps/mcp` → dynamic MCP server on Vercel. A `prebuild` script
  (`apps/mcp/scripts/copy-data.mjs`) copies `data/threads/` and
  `data/members.json` from the repo root into `apps/mcp/data/` so they ship
  with the serverless function bundle. The runtime reads from
  `process.cwd()/data` — see `apps/mcp/src/lib/data.ts`. We deliberately
  avoid `outputFileTracingRoot` pointing above the project root because
  Vercel double-prefixes such absolute paths during deploy.

**Only the frontend deploys itself.** Cloudflare Workers Builds is wired to git and
rebuilds the site on every push to main that touches more than sidecars; `apps/mcp` is not, and was deployed by hand until #85 —
which is to say it stopped. Its last deploy was 2026-05-22 and it served data
ending 2026-05-19 while the site was three months ahead, and nothing noticed,
because the endpoint answers 200 and `tools/list` works. **It was never broken,
only old** — which is the failure mode uptime checks structurally cannot see,
and `uptime.yml` never touched it anyway.

So `daily-batch.yml`'s **`deploy-mcp`** job publishes it, right after the data
commit, on every morning whose commit step pushed. Read what a green
`deploy-mcp` actually promises. Usually: **the server agrees with the commit it
deployed** (per-date thread counts, not content), not that every date of the
day is there: a publish job that fails after its push is still deployed
(`!cancelled()`), and its own red says which dates are missing. Since #94 a
green can also mean less: **the deployment was still in progress when the job
stopped waiting** (a `::warning::` says so, and says production was NOT
verified), and no earlier tagged deployment was left ERROR/CANCELED with no
tagged READY after it (a hand deploy does not count), stuck for 20 hours, or
unreadable — nor was the previous one itself unverified (READY only after its
own run stopped polling, which it records as `ogPollUntil`): two unverified
mornings in a row are red, because the served data was not compared on either. The next run that deploys reads how that
deployment ended. Five things about it are load-bearing:

- It checks out **the commit the publish pushed** (#88): the commit step writes
  `published_sha` after a successful push, and the job both starts on it and
  checks it out. **Not** `github.ref_name`: a push that landed in between would
  go to production without this run having published it, and the freshness check
  would agree with itself. **Not** `github.sha`: on a scheduled run that is main
  as it was when the run started, i.e. before the data commit this job exists to
  publish — and it is what an empty `ref` means to `actions/checkout`, so the
  `if:` is what stops an empty SHA.
- It runs `node apps/mcp/scripts/copy-data.mjs` **locally, before deploying**.
  `vercel deploy` uploads `apps/mcp` alone, so the repo-root `data/` is not
  there for the remote prebuild to copy from — it would only re-verify whatever
  was last bundled, and succeed.
- It deploys with the CLI locked in `tools/vercel-cli/`, not with npx (#89).
  `npx vercel@X` pins the CLI only: it resolves the dependencies below it again
  every morning and runs their install scripts in the step that holds
  `VERCEL_TOKEN`. A step without the token runs `npm ci`; the deploy step runs
  `node_modules/.bin/vercel` by path. It is not a devDependency of `apps/mcp`
  because Vercel's build installs those too (28 → 314 packages).
- It decides from **the deployment's own state, not from how long it waited**
  (#94). `scripts/mcp_deploy_status.py` creates the deployment with
  `--no-wait`, reads its `readyState` with `vercel inspect` until it is final or
  the budget ends (35 minutes, and never past 53 minutes after the job's first
  step), and tags it with `--meta` so the next run can find it in `vercel list`.
  Killing or losing the CLI never cancelled the remote build, so the old "exit 1
  on a non-zero CLI" reported deploys that landed late as red. The decision
  table is in the helper and in `scripts/tests/test_deploy_mcp_late.py`; the
  edges worth knowing: still in progress at the budget is a green warning; not
  one successful state read is red (the CLI or `--scope` is broken, and the
  annotation quotes its first error); CANCELED, or a stale in-progress read,
  is left to the served data, where a count match only counts if the counts
  moved during this deploy.
- It then runs `scripts/check_mcp_freshness.py` (skipped only on that
  in-progress warning — the server still answers with the previous deployment
  then), which asks the live server for
  `list_dates` and compares **the whole index** — every date and its thread
  count — against the committed `data/threads/`. Not the newest date alone: the
  pipeline re-visits a 30-day window, so most mornings only backfill existing
  dates and a quiet Diet day adds none, and a newest-date check passes on all of
  them. Deploying is not the same as having deployed.

When the commit step pushed nothing (the publish died, the push was refused, only
the early sidecar push landed, or there was nothing to push), `deploy-mcp` is
skipped: the server keeps what it has and its freshness is not checked. Whatever
else is waiting — a deploy that failed the day before, a commit pushed to main by
hand — goes out with the next run that pushes.

To retry a failed deploy, re-run **the `deploy-mcp` job alone**, and only while no
later run has deployed: it deploys its own run's commit again, so an old run
takes production back to old data and is green about it. "Re-run failed jobs" on
a morning the publish was red too repeats the publish from the commit the run
started at, summaries included, and can end with `deploy-mcp` skipped. Nothing
checks that main still contains the commit either: one removed from main after
the push is still deployed, under a green job, as long as GitHub serves it.
Withdrawing content from the MCP server takes a deploy of a commit without it.
A re-run creates a new deployment and does not wait for the previous one to
finish; it does read how the previous tagged one ended, as every run does.

**`VERCEL_TOKEN` lives in the `mcp-production` GitHub environment, whose
deployment-branch policy allows `main` only — NOT as a repository secret**, and
that is the enforcement rather than the job's `if:`. `workflow_dispatch` runs the
workflow definition from the *selected ref*, so a branch condition added to this
file exists only on refs that already have it: every branch predating it can
still deploy to production. The gate cannot gate itself. Gating the credential
instead binds refs this repo has not seen — a job on another branch naming the
environment is refused by GitHub, and an old version that does not name it gets
an empty token and stops at the guard. **Re-adding the token as a repository
secret re-opens the hole, and no test can see that.** Verified 2026-08-23 by
deleting the repository secret and re-running: the deploy stayed green.

The token must be scoped to the *team* that owns `open-gikai-mcp` — a
personal-scope token cannot see a team project and the CLI reports that as
`Error: Project not found`, quoting ids that are perfectly correct. A missing or
unscoped token **fails the job red** rather than skipping: the day's data is
already pushed by then, so the red costs nothing but attention, and a warning
nobody reads is precisely how this went stale for three months.

The freshness comparison and the deploy wiring are fenced by
`scripts/tests/test_mcp_freshness.py` (the SHA from the push to the checkout by
`test_deploy_mcp_sha.py`) — including the environment, because
asserting the `if:` alone passes on the arrangement that is provably
bypassable. How the CLI is installed and run is fenced by
`scripts/tests/test_vercel_cli_lock.py`.

**Raising the Vercel CLI version.** No CI job installs `tools/vercel-cli`, so the
install is checked by hand, on Node 22 like the job:

```bash
cd tools/vercel-cli
rm -rf node_modules   # so the lock is not derived from this machine's install
npm install --package-lock-only --ignore-scripts --save-exact vercel@X.Y.Z
# Review the lock BEFORE installing: new "hasInstallScript" entries, and that
# @vercel/vc-native-linux-x64 is there at the new version.
git diff package-lock.json
npm ci && ./node_modules/.bin/vercel --version
./node_modules/.bin/vercel deploy --help   # loads the CLI proper, --version does not; prints help and exits 2
# #94's helper depends on these too: deploy --no-wait/--json/--meta,
# inspect --json/--scope, list --environment/--json/--limit/-m/--status.
./node_modules/.bin/vercel inspect --help && ./node_modules/.bin/vercel list --help
cd ../.. && python -m pytest scripts/tests/test_vercel_cli_lock.py scripts/tests/test_deploy_mcp_late.py
```

The fake CLI in `test_deploy_mcp_late.py` encodes what 59.3.0 prints, and a
new version can change it without any test noticing: `deploy --json` gives
`.id` (or `.deployment.id`), `inspect --json` gives `readyState` and exits 1
*with* JSON on ERROR/CANCELED, `list --json` gives `deployments[].state`,
`createdAt` (ms) and `meta`; `inspect` ignores `VERCEL_ORG_ID` (hence its
`--scope`). Re-read those in the new `dist/` before committing. If the JSON
shape moves, every morning becomes "not one read succeeded" — red, not silent.

Commit both files. The real deploy is first exercised by the next `deploy-mcp`.

**The site has the same check, `verify-site`** (#102). Cloudflare Workers Builds
deploys the site outside this workflow, so a build that fails — or never starts,
because the watch paths skip sidecar-only pushes — leaves the old site answering
200. `verify-site` (which, unlike `deploy-mcp`, checks out the branch tip and runs
even when this run pushed nothing, because the site is built from every push; do
not align the two) runs
`scripts/check_site_freshness.py`, which reads `/__deployment.json` (per-date
thread counts written at build time) and compares it with the committed
`data/threads/` — 31 attempts, 60 s apart (30 minutes), up to ~46 minutes counting each
fetch's own timeout; a red is reported by `notify-downstream-failure`, the
notifier it shares with `deploy-mcp` — split from the publish's `notify-on-failure`
in #90 so a publish failure no longer waits out these two. Its green
means only that **the site agrees with the branch tip**, not
that today's threads exist (the publish's own red says that), and it stops at the
first match — a stale build landing later that morning is caught only the next
morning. Fenced by `scripts/tests/test_site_freshness.py`, which also pins the
premise of the watch-path exclude (the build reads nothing under
`data/pending-batches/`).

Because the frontend uses static export, **server-side features (Route
Handlers, dynamic API routes, middleware) cannot be added under `src/app/`**.
Anything requiring a runtime belongs under `apps/`.

## Git Conventions

- **Conventional Commits**: All commit messages must follow the format:
  - `feat:` new feature
  - `fix:` bug fix
  - `ci:` CI/CD changes
  - `docs:` documentation
  - `refactor:` code restructuring
  - `test:` test additions/changes
  - `chore:` maintenance/deps
- **Issue titles**: English (body can be Japanese)
- **Branch strategy**: Direct to main for now; PRs for larger changes

## Coding Conventions

- Use TypeScript strict mode
- Components use functional style with hooks
- Code comments in English
- User-facing text in Japanese
- Use Tailwind CSS for styling (no CSS modules)
- Data types follow the schema defined in HANDOFF.md (see `Thread`, `Speech`, `Member` types)

## API Notes

- NDL API responses are in Japanese; field names are in camelCase English
- Diet records are public domain (Copyright Act Article 13)
- kantei.go.jp press conferences are scraped from the PM's official website
- Council adapter uses PyMuPDF for PDF text extraction and BeautifulSoup for HTML scraping
- Rate limiting: be respectful of NDL API, kantei.go.jp, and cao.go.jp usage

## 品質ゲート（Gate3 — 実装完了時の標準フロー）

- 非自明な変更（複数ファイル・設計判断・データ取得アダプタ / ビルドパイプラインに触れる変更）の
  完了時は `/code-gate` を実行し **critical 0 まで**ループする。標準起動は headless `/goal` 経由:
  ```bash
  timeout 3600 claude -p "/goal /code-gate を実行し critical 0 を達成する。5回で打ち切り" \
    --permission-mode acceptEdits
  ```
- 受け入れ基準（機械判定）: `scripts/check.sh`（CI の lint・Python テスト・build・E2E に `npm run validate` と `tests/unit` を足して並列で実行）。
  動かして確かめる手順は `.claude/skills/verify/SKILL.md`、レビューの観点は `REVIEW.md`。個別に回すなら `npm run lint && npm run validate`。
  `scripts/` の Python を触ったら `python -m pytest scripts/tests`（resume/batch_state の
  ユニットテストがある — フロントには無い）。表示に影響する変更は `npm run test:e2e` を追加実行。
  **依存は `requirements-dev.lock` から入れる**（`pip install --no-deps --only-binary=:all: -r requirements-dev.lock && pip check`）。
  ci.yml が走らせるのと同じ1行で、推移依存まで含めた閉包を固定した lock なので、`--no-deps` でも
  欠けがあれば `pip check` で落ちる。dev の lock は本番の `requirements.lock` を制約にして生成
  するので、**パイプライン本体の依存の上位集合**を同じ版で含む（#93）。
  **Python は 3.12**（CI と同じ）。既定の `python` が 3.8 の環境では pin した版が解決できないので `python3.12 -m venv` を切ること — ここがずれていると
  「ローカルは緑、CI は赤」ではなく**「両方緑だが違うものを検査している」**になる。
  pyyaml が入っていないと daily-batch.yml を読む契約テスト群が `importorskip` で
  **静かに skip** され、緑のまま「exit コード契約・held/abandoned の扱い・action バージョンの
  下限」が検査されない。ローカルで skip 数が出ていたら、それは合格ではなく計測していない意味。
  **直接依存の版は requirements.txt / requirements-dev.txt に書き、lock は手で直さない**。
  pin を変えたら、`requirements.txt` 先頭の `uvx` の1行で両方の lock を作り直して同じコミットに
  入れる（間接依存のセキュリティ修正を取り込むときも同じ1行）。ワークフローの
  `pip install` 行にパッケージ名を足さないこと（名前を書いた瞬間、それは誰も pin していない
  バージョンになる ＝ #80 そのもの）。`anthropic` の上限を守るのは
  `test_the_anthropic_pin_matches_what_the_summary_layer_imports` で、
  **バージョン文字列ではなく結合**を見る: `scripts/` が旧 HTTP ライブラリ（`httpx2` の
  フォーク元）を import した時点で、1.0 以上を許さない上限を要求する。#80 で `scripts/` は
  `httpx2` に移り `anthropic` は 1.x に上がったので、今その要求は空回りで、旧ライブラリの
  import を戻すと赤になる。
- 単発の小修正（数十行以下）は Gate 省略可。ただしスクレイパーのレート制御・公開データの
  生成ロジックに触れる diff はサイズによらず Gate 対象。
