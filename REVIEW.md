# Review instructions

A failure in this repo is one of these. They are always Important:

- The site says something a speaker did not say, or treats speakers or parties differently.
- Published data is lost, truncated or attached to the wrong meeting or person.
- A check, job or script reports success when the work did not happen.

What to look at:

- Summary layer (`scripts/summarize.py`, `scripts/pipeline/{grouper,summarizer,prompts}.py`):
  hold it to "Summary Layer Invariants" in CLAUDE.md. No state between runs, no sampling
  parameters, requests only through the shared builders.
- Writers of committed JSON go through `write_json_atomic` / `writeJsonAtomic`. In readers,
  "unreadable" is not "absent".
- `summarize.py` exit codes and `.github/workflows/daily-batch.yml` are one contract. A change
  to either needs the other checked.
- Workflows, deploy scripts and lockfiles: ask what happens when the step is skipped, retried
  or run from an old branch, and whether a secret becomes reachable.
- A test added for a bug must fail without the fix.

How to report:

- A claim about behaviour needs a file and line as evidence.
- If a bug is one of a pattern, name every place it occurs.
- Skip `data/`, `public/feed.xml`, lockfile contents, and anything `scripts/check.sh` checks.
- Style and naming are a Nit. Report at most five.
- On a second review, look only at what changed since the first.
