---
name: verify
description: Check a change to OpenGIKAI by running the part it touches (the built site, the MCP server, or the data pipeline) and trying to break it. Use before committing or opening a PR for any change to what the site, server or pipeline does; not for docs-only changes.
---

Two parts: the checks CI gates on, then the changed part running for real.
Work from the repository root. Nothing here needs an API key or changes a file git tracks.

## 1. Run the checks

```bash
scripts/check.sh
```

Lint, data validation, unit tests, Python tests, build and E2E, in parallel. About a minute on a
recent Mac and two to three on four cores; allow 13 GB of memory. Exit 2 means setup failed
and nothing was judged: report that, not a pass.
On a failure, read the log it names and fix the cause. Do not retry until it passes.

It leaves the built site in `out/` and the Python environment in
`node_modules/.cache/check-venv`, both used below.

## 2. Run what changed

Go through the changed behaviour as a user would, then try something that should fail.

### Site (`src/`, `public/`, page data)

```bash
npx serve out -l 3211 --no-clipboard & SERVER=$!
./node_modules/.bin/playwright screenshot --viewport-size=1280,900 --wait-for-timeout=1500 http://localhost:3211/ /tmp/desktop.png
./node_modules/.bin/playwright screenshot --viewport-size=390,844 --wait-for-timeout=1500 http://localhost:3211/ /tmp/mobile.png
kill "$SERVER"
```

Open the pages the change affects, not only `/`, and look at the images. For behaviour
(search, reading level, following a member), drive it with a short Playwright script.
Try: a page with little data, a long name, a URL that does not exist (404).

### MCP server (`apps/mcp/`)

```bash
cd apps/mcp && npm ci && npm run build
./node_modules/.bin/next start -p 3111 & SERVER=$!
curl -s --retry 10 --retry-connrefused localhost:3111/api/mcp
curl -s localhost:3111/api/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_dates","arguments":{}}}'
kill "$SERVER"
```

Call the tool you changed. Try: an id that does not exist (`-32602`), an unknown tool
(`-32601`), a body that is not JSON (HTTP 400, `-32700`).

### Pipeline (`scripts/`)

```bash
PATH="$PWD/node_modules/.cache/check-venv/bin:$PATH"; W="$(mktemp -d)"
python scripts/fetch_ndl.py --date-from 2026-12-15 --output-dir "$W/raw"
ANTHROPIC_API_KEY= python scripts/summarize.py --date 2026-12-15 --raw-dir "$W/raw" --output-dir "$W" --dry-run
```

This date has one meeting (147 speeches). The fetch needs access to `kokkai.ndl.go.jp`; ask
for one date, not a range. The dry run stops before any summary request, so summary logic is
covered only by the tests in `scripts/tests`: say so. Always pass a temp output folder, and
never run without `--dry-run` here: that spends money and writes public data.
Try: a date with no raw file (exits 1 and says so).

## 3. Report

Say what you ran, paste the output that shows the change working, attach or describe the
screenshots, and list what you could not check. `git status` should show only your change.
