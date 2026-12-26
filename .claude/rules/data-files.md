---
paths:
  - "scripts/**"
  - "apps/mcp/scripts/**"
  - "apps/mcp/src/lib/data.ts"
  - "src/lib/data.ts"
  - ".github/workflows/daily-batch.yml"
---
# Writing and reading committed data files

Loaded when a matching file is opened. Index: `CLAUDE.md`, "Pipeline rules".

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
that the entries exist, because a wrecked directory passes an existence check.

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
first (deliberately); it is kept because `HEAD`-side corruption is still its to see. An entry's presence is not a claim of protection.
