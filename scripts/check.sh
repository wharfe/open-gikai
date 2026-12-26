#!/usr/bin/env bash
# Run what CI gates a pull request on, from any checkout (a fresh clone included),
# plus `npm run validate` and tests/unit, which CI does not run.
#
#   scripts/check.sh        exit 0 = every check ran and passed, 1 = something failed,
#                           2 = the checks could not be set up (nothing was judged)
#
# Independent checks run at the same time; the E2E tests wait for the build they test.
# The build rewrites committed files (sitemaps, feed, data/members.json with --fix), so
# it runs in a temporary copy: your files are only read. `out/` is replaced at the end.
# Logs: node_modules/.cache/check/<name>.log
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT" || exit 2

CACHE="$ROOT/node_modules/.cache/check"
VENV="$ROOT/node_modules/.cache/check-venv"
INSTALLED="$ROOT/node_modules/.cache/check-npm-installed"
TMP=""
STARTED=$(date +%s)

die() { echo "check.sh: $*" >&2; exit 2; }

# --- Setup -------------------------------------------------------------------

# Same majors as ci.yml. A different runtime can pass while CI fails.
node_major() { node -p 'process.versions.node.split(".")[0]' 2>/dev/null; }
if [ "$(node_major)" != 22 ] && command -v mise >/dev/null 2>&1; then
  node_dir="$(mise where node@22 2>/dev/null)" && PATH="$node_dir/bin:$PATH"
fi
[ "$(node_major)" = 22 ] || die "Node 22 is required (found: $(node -v 2>/dev/null || echo none))"

# Both files: `npm ci` is what rejects a package.json that the lock does not match.
if ! cat package.json package-lock.json | cmp -s - "$INSTALLED"; then
  echo "setup: npm ci"
  npm ci --no-audit --no-fund >&2 || die "npm ci failed"
  mkdir -p "$(dirname "$INSTALLED")" || die "cannot write to node_modules"
  cat package.json package-lock.json > "$INSTALLED"
fi

if ! cmp -s requirements-dev.lock "$VENV/installed.lock"; then
  echo "setup: Python 3.12 venv"
  rm -rf "$VENV"
  # Same install line as ci.yml: the lock is the only source of versions.
  if command -v uv >/dev/null 2>&1; then
    uv venv -q --seed --python 3.12 "$VENV" || die "uv could not create a Python 3.12 venv"
  else
    python3.12 -m venv "$VENV" || die "Python 3.12 (or uv) is required"
  fi
  if ! (
    PATH="$VENV/bin:$PATH"
    pip install --no-deps --only-binary=:all: -r requirements-dev.lock && pip check
  ) >&2; then
    die "Python dependencies did not install"
  fi
  cp requirements-dev.lock "$VENV/installed.lock"
fi
# On PATH, not only called by path: some tests run workflow steps that call `python`.
PATH="$VENV/bin:$PATH"
export PATH

# An inherited E2E_BASE_URL would test a deployed site instead of this build.
unset E2E_BASE_URL
export FORCE_COLOR=0

# --- Cleanup -----------------------------------------------------------------

# Every descendant, not only direct children: npm and pytest start their own.
descendants() {
  ps -axo pid=,ppid= | awk -v root="$$" '
    { parent[$1] = $2 }
    END {
      for (p in parent) {
        a = parent[p]
        while (a in parent && a != root) a = parent[a]
        if (a == root) print p
      }
    }'
}

cleanup() {
  trap - EXIT INT TERM
  local pids
  pids="$(descendants)"
  # shellcheck disable=SC2086
  kill $pids 2>/dev/null
  wait 2>/dev/null
  [ -z "$TMP" ] || rm -rf "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Bounded, and after the trap that stops children: this download has hung for hours.
npx playwright install chromium >&2 &
installing=$!
waited=0
while kill -0 "$installing" 2>/dev/null; do
  [ "$waited" -lt "${CHECK_BROWSER_TIMEOUT:-300}" ] || die "the Chromium download did not finish in time"
  sleep 1
  waited=$((waited + 1))
done
wait "$installing" || die "Playwright could not install Chromium"

rm -rf "$CACHE"
mkdir -p "$CACHE" || die "cannot create $CACHE"
# Outside the repository: some tests need a directory that is in no git repo.
TMP="$(mktemp -d)" || die "mktemp failed"

# The build's copy: every tracked or new file as it is now, and node_modules (cloned
# or hard-linked where the filesystem can; a symlink would not build with Turbopack).
SITE="$TMP/site"
mkdir "$SITE" || die "cannot create $SITE"
git ls-files -z --cached --others --exclude-standard \
  | while IFS= read -r -d '' f; do [ ! -e "$f" ] || printf '%s\0' "$f"; done > "$TMP/list"
tar --null -T "$TMP/list" -cf - | tar -xf - -C "$SITE" || die "cannot copy the working tree"
copy_modules() {
  local how
  for how in "-Rc" "-al" "-R"; do
    cp "$how" node_modules "$SITE/node_modules" 2>/dev/null && return 0
    rm -rf "$SITE/node_modules"
  done
  return 1
}
copy_modules || die "cannot copy node_modules"

# --- Checks ------------------------------------------------------------------

# nproc first: it respects a container's CPU limit.
cores="$(nproc 2>/dev/null || getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"
jobs_n=$((cores / 2)); [ "$jobs_n" -ge 2 ] || jobs_n=2; [ "$jobs_n" -le 8 ] || jobs_n=8

# run <name> <command...>: log the output, record the exit code and seconds.
run() {
  local name="$1" rc=0 t0; shift
  t0=$(date +%s)
  "$@" > "$CACHE/$name.log" 2>&1 || rc=$?
  echo "$rc $(($(date +%s) - t0))" > "$CACHE/$name.rc"
}

# Deal the collected tests out to parallel processes, then compare the number that
# passed with the number collected: a test that was skipped or never ran was not
# measured (see the quality gate in CLAUDE.md), so it must not look like a pass.
python_tests() {
  cd scripts || return 1
  local total passed=0 as_root=0 bad=0 i n pids=""
  # addopts= drops the -q in pytest.ini; a second -q would print no test ids.
  python -m pytest --collect-only -q -o addopts= -p no:cacheprovider > "$TMP/collected" 2>&1 \
    || { cat "$TMP/collected"; return 1; }
  grep '^tests/.*::' "$TMP/collected" > "$TMP/ids"
  total=$(wc -l < "$TMP/ids" | tr -d ' ')
  [ "$total" -gt 0 ] || { echo "no tests collected"; return 1; }
  awk -v n="$jobs_n" -v out="$TMP/ids." '{ print > (out NR % n) }' "$TMP/ids"
  for ((i = 0; i < jobs_n; i++)); do
    python -m pytest "@$TMP/ids.$i" --color=no -rsfE -o addopts= -p no:cacheprovider --basetemp="$TMP/py$i" \
      > "$CACHE/python-$i.log" 2>&1 &
    pids="$pids $!"
  done
  for i in $pids; do wait "$i" || bad=1; done
  for ((i = 0; i < jobs_n; i++)); do
    n=$(grep -oE '[0-9]+ passed' "$CACHE/python-$i.log" | tail -1 | cut -d' ' -f1)
    passed=$((passed + ${n:-0}))
  done
  echo "$passed of $total tests passed"
  grep -ahE '^(FAILED|ERROR|SKIPPED|E  )' "$CACHE"/python-*.log
  # Tests about unreadable files cannot work as root, which ignores permissions.
  if [ "$(id -u)" = 0 ]; then
    as_root=$(grep -ahE '^SKIPPED \[1\] .*[^a-z]root[^a-z]' "$CACHE"/python-*.log | wc -l | tr -d ' ')
    echo "not measured because this is root: $as_root"
  fi
  [ "$bad" = 0 ] && [ $((passed + as_root)) = "$total" ] && return 0
  echo "full logs: node_modules/.cache/check/python-*.log"
  return 1
}

# CI=1 refuses to reuse a server already on port 3200, which could be another
# checkout's build. Do not use E2E_BASE_URL for this: it skips the analytics tests.
e2e() {
  cd "$SITE" && CI=1 npx playwright test --reporter=list --retries=0 --workers="$jobs_n"
}

build() { cd "$SITE" && npm run build; }

echo "checks: lint, validate, unit, python, build, then e2e ($jobs_n at a time)"
run lint npm run lint &
# Without --fix, unlike the build: committed data that needs repairing must fail.
run validate npm run validate &
run unit node --test tests/unit/*.test.mjs &
run python python_tests &
run build build &
build_pid=$!
wait "$build_pid"
read -r build_rc _ < "$CACHE/build.rc"
if [ "$build_rc" = 0 ]; then
  rm -rf "$ROOT/out" && cp -R "$SITE/out" "$ROOT/out"
  run e2e e2e
  if grep -qE '^ +[0-9]+ skipped' "$CACHE/e2e.log"; then
    echo "skipped tests count as failures" >> "$CACHE/e2e.log"
    echo "1 0" > "$CACHE/e2e.rc"
  fi
else
  echo "not run: the build failed" > "$CACHE/e2e.log"
  echo "1 0" > "$CACHE/e2e.rc"
fi
wait

# --- Report ------------------------------------------------------------------

failed=""
for name in lint validate unit python build e2e; do
  rc=missing; secs=0
  [ -f "$CACHE/$name.rc" ] && read -r rc secs < "$CACHE/$name.rc"
  if [ "$rc" = 0 ]; then
    echo "ok    $name (${secs}s)"
  else
    echo "FAIL  $name (exit $rc)"
    failed="$failed $name"
  fi
done
grep -ahE '^[0-9]+ of [0-9]+ tests passed|^not measured' "$CACHE/python.log"
echo "total $(($(date +%s) - STARTED))s"

[ -z "$failed" ] && exit 0
for name in $failed; do
  echo "--- $name: node_modules/.cache/check/$name.log" >&2
  tail -40 "$CACHE/$name.log" >&2
done
echo "failed:$failed" >&2
exit 1
