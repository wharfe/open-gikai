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

1. **Stateless**: No Memory tool, no carrying state across runs. A speech summarized today must produce the same *prompt* if re-summarized tomorrow on the same model — nothing about a previous run may reach it. (The promise is the same prompt, not the same output: the API does not let us pin output, see invariant 2. Do not reword it to "same output" — that reading produced the #47 → #51 loop.)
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
   **Every request also carries `output_config`**, the JSON schema of its answer (#169), kept next to the
   prompts in `prompts.py`. It repeats the shape the prompt shows and nothing else: a rule about content
   (allowed labels, lengths, counts) goes in the prompt text, never in the schema
   (`test_output_schemas.py`).
   Every request goes through one of three builders — `grouper.build_grouping_request` /
   `build_outcome_request` and `summarizer.build_summary_request` — and the synchronous paths reuse the same
   message builders, so the daily run and a manual recovery run send byte-identical prompts. Build a request
   by hand and that guarantee is gone. `scripts/tests/test_determinism.py` guards both halves: it calls the
   builders for real values, and separately AST-sweeps every summary-layer module for a hand-rolled request
   that bypassed them. The recurring failure is a sibling script drifting from the rule, so it also *imports*
   `batch.py` / `bulk_batch.py`, because a test that only reads source cannot see an import failure.
   `scripts/tests/test_batch_requests.py` also drives both scripts' `run`
   up to each phase's submit against conftest's fake client, whose `batches.create` refuses any param outside
   the allowlist (and, since #168, duplicate `custom_id`s, as the API does) — the AST sweep cannot follow a param added to a builder's output after the call
   (`req["params"]["temperature"] = 0`), the wire check can.
3. **Prompt-only behavior**: All summarization rules live in `prompts.py` and are open-source. No retrieval-augmented prompts, no examples sourced from prior runs.
4. **No conversational UI inside OpenGIKAI's domain**: Chat answers are non-deterministic and break the "Claude AI summary" transparency label. External MCP server (separate Vercel project) is fine because clients bring their own LLM and we expose only deterministic JSON.

### What IS allowed
Auxiliary information layers (news enrichment, members extraction, sitemap generation, OGP image generation, ministry hub pages, lex-diff cross-links) may use LLM/agent patterns. They affect *which* context surfaces alongside a thread, not *what* a speech says. Example: `scripts/pipeline/news_ranker.py` uses Claude with temperature=0 and prompt caching to filter Bing News candidates — that is auxiliary, not summary. (It may keep `temperature=0` because it runs on Haiku 4.5, which still accepts sampling params; the summary layer may not, because it runs on Claude 5 — see invariant 2. Do not copy either setting across that line without checking the model. Since anthropic 1.x the SDK's `create()` no longer takes `temperature` as a keyword, so the ranker sends it via `extra_body` — `scripts/tests/test_news_ranker.py` drives that call through the real SDK, because the fake client the other tests use accepts any keyword (#80).)

`src/lib/ministry.mjs` is a related auxiliary module: it deterministically maps a government-witness (政府参考人) member to a ministry from their `role` string (no LLM), powering the `/gov` hub pages, member-page breadcrumbs, sitemap-gov, and IndexNow. It is **plain ESM (+ `ministry.d.mts`)** rather than TS so the node-run build scripts (`scripts/generate-sitemap.mjs`, `scripts/notify-indexnow.mjs`) can import it — the repo has no tsx/ts-node. Politicians are excluded inside its API (m_-prefixed IDs only + political-title blocklist; `rank` is NOT used — it misclassifies bureaucrats). `data/lexdiff-mapping.json` (outbound law cross-links, consumed by `summarize.py`) is similarly auxiliary.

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

## Pipeline rules (details load with the files they cover)

The full rules are in `.claude/rules/`. Claude Code loads each one when a file it covers is opened;
if you work on the area without opening one (a `git` command, a review, another tool), read it first.

| file | covers | the rules that must not be missed |
|---|---|---|
| `data-files.md` | writing and reading committed JSON, the MCP bundle copy, corrupt files | Python writes JSON only through `write_json_atomic`, JS through `writeJsonAtomic`. Unreadable is not absent. Each reader answers a corrupt file differently on purpose: do not unify them. |
| `summarize-run.md` | pending batches, meeting ids, `summarize.py` exit codes, the smoke request | **Do not `git rm` a held sidecar** to clear a red run: it can lose paid results. Bump `SCHEMA_VERSION` when the hashed params change. Change the exit codes and the `-eq` tests in `daily-batch.yml` in one commit. |
| `publish-push.md` | the commit step's push, retries, reset detection, validating a rebased tree | The push is the publish. Rebase, never merge or force. Change the step's baseline check and `_early_push_refusal` together. |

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
│   ├── wrangler-cli/ Locked wrangler that Cloudflare Workers Builds runs (`run.sh`)
│   └── vercel-cli/   Locked Vercel CLI that `deploy-mcp` runs (package.json + lockfile only)
├── data/             Generated JSON data (consumed by both frontend SSG and MCP server)
└── public/           Static assets
```

The repo deploys to **two hosts**:

- Root → frontend SSG (open-gikai.net). `next.config.ts` sets `output: "export"`;
  Cloudflare Workers Builds runs `npm run build` plus
  `scripts/write_deploy_manifest.py` (writes `out/__deployment.json`) and
  `wrangler deploy` uploads `out/` as static assets. Wrangler comes from the lock in
  `tools/wrangler-cli/`, through its `run.sh` (#154): the dashboard names that path, so
  moving it stops the deploys. Pushes that touch only
  `data/pending-batches/` are skipped by the build watch paths. Build/deploy
  commands and variables live in the Cloudflare dashboard — the table in
  `docs/cloudflare-cutover.md` is their record.
- `apps/mcp` → dynamic MCP server on Vercel. A `prebuild` script
  (`apps/mcp/scripts/copy-data.mjs`) copies `data/threads/` and
  `data/members.json` from the repo root into `apps/mcp/data/` so they ship
  with the serverless function bundle. The runtime reads from
  `process.cwd()/data` — see `apps/mcp/src/lib/data.ts`. We deliberately
  avoid `outputFileTracingRoot` pointing above the project root because
  Vercel double-prefixes such absolute paths during deploy.

**Only the frontend deploys itself.** Cloudflare Workers Builds is wired to git and
rebuilds the site on every push to main that touches more than sidecars; `apps/mcp` is not.
An out-of-date MCP server still answers 200 and `tools/list` works, so an uptime
check cannot see it, and `uptime.yml` does not cover it. Deployed by hand, it once
served data three months old before anyone noticed (#85).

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
- Data types are defined in `src/types/index.ts` (see `Thread`, `Speech`, `Member`)

## API Notes

- NDL API responses are in Japanese; field names are in camelCase English
- Diet records are public domain (Copyright Act Article 13)
- kantei.go.jp press conferences are scraped from the PM's official website
- Council adapter uses PyMuPDF for PDF text extraction and BeautifulSoup for HTML scraping
- Rate limiting: be respectful of NDL API, kantei.go.jp, and cao.go.jp usage

## 品質ゲート（Gate3 — 実装完了時の標準フロー）

- 非自明な変更（複数ファイル・設計判断・データ取得アダプタ / ビルドパイプラインに触れる変更）の
  完了時は、変更したセッションの中で `/code-gate` を実行する。回数の上限と省略の条件はグローバル
  CLAUDE.md の「ゲート枠組み」に従う。
- 受け入れ基準（機械判定）: `scripts/check.sh`（CI の lint・Python テスト・build・E2E に `npm run validate` と `tests/unit` を足して並列で実行）。
  動かして確かめる手順は `.claude/skills/verify/SKILL.md`、レビューの観点は `REVIEW.md`。個別に回すなら `npm run lint && npm run validate`。
  `scripts/` の Python を触ったら `python -m pytest scripts/tests`、`src/lib/ministry.mjs` を触ったら
  `node --test tests/unit/*.test.mjs`。表示に影響する変更は `npm run test:e2e` を追加実行。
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
- この repo の追加条件: スクレイパーのレート制御・公開データの生成ロジックに触れる diff は、
  サイズによらず Gate 対象。
