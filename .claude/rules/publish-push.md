---
paths:
  - ".github/workflows/daily-batch.yml"
  - "scripts/summarize.py"
  - "scripts/rescue_unpushed.sh"
  - "scripts/validate-data.mjs"
  - "scripts/tests/test_push_race.py"
  - "scripts/tests/test_rebased_tree.py"
  - "scripts/tests/test_run_rescue.py"
  - "scripts/tests/test_sidecar_commit.py"
---
# The final push is the publish

Loaded when a matching file is opened. Index: `CLAUDE.md`, "Pipeline rules".

## The final push is the publish (#82)

The commit step's `git push` is the only thing that makes a run's work exist. The runner is
ephemeral, so a commit that is not pushed is destroyed with it (since #149 the steps after a failed
push try to save its paid work as an artifact; see "Restoring an unpushed daily-batch run" in `CLAUDE.md`) — and `AHEAD` is measured against the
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
for the same reason the exit-3 contract (`summarize-run.md`) does.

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
