"""#94: a deploy that lands after our wait must not be reported red.

`deploy-mcp` used to run `vercel deploy --prod` (which waits on the remote
build) and `exit 1` on any non-zero exit. Killing or losing the CLI does not
stop the remote build, so a deploy that landed after the CLI gave up was a red
job over a server serving the new data — a false red. Since #94 the deploy step
runs scripts/mcp_deploy_status.py, which creates the deployment with
`--no-wait`, reads its `readyState`, and decides from that and the served data.

These tests run the workflow's OWN Deploy and Verify `run:` scripts, extracted
from daily-batch.yml, in a scratch tree where:

* the locked CLI path holds a fake `vercel` that plays a scripted scenario. It
  refuses an `inspect` without `--scope "$VERCEL_ORG_ID"` (the real one ignores
  VERCEL_ORG_ID) and a `deploy`/`list` WITH one (they resolve the project from
  the env ids; --scope only adds a team lookup that can fail), returns exit 1 *with* JSON for ERROR and
  CANCELED like the real `inspect`, and fails the test if the token value is
  ever on an argv. A deploy WITHOUT `--no-wait` is the old waiting CLI: it loses
  its connection (exit 1, no JSON) and the deployment lands anyway — so if the
  workflow is reverted to the pre-#94 step, the late-landing test goes red.
* the MCP server is a local HTTP server; the copies of the helper and of
  check_mcp_freshness.py in the scratch tree point at it (their DEFAULT_URL is
  rewritten, and the copy's retry sleep shortened). Nothing here touches the
  network or a real Vercel CLI: `npm`, `npx`, `yarn`, `pnpm`, `bun` and `vercel`
  on PATH are traps that fail the test if anything runs them.

Decision-table rows covered (spec.md of #94):
ready×{match, mismatch}; ERROR; CANCELED×{counts moved, counts same};
pending×{none, ok, failed, stuck, unread}; unknown (stale BUILDING)×{counts
moved, counts same}; unreadable×{CLI error, garbage JSON, unknown readyState,
hang}; missing outputs; no id×{list 0, 1, 2, failed}; create timeout;
inspect hang within the deadline; job-start deadline; previous×{READY,
superseded, failed, stuck, pending, unread, missing createdAt}.
"""

import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

import mcp_deploy_status as mds

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "daily-batch.yml"
TOKEN = "tok-test-9f3c-not-a-real-token"
RUN_ID = "4242"
ATTEMPT = "1"
OLD_INDEX = {"2026-12-10": 2}
COMMITTED = {"2026-12-10": 2, "2026-12-11": 1}
NOW_MS = int(time.time() * 1000)
HOUR_MS = 3600 * 1000


# --------------------------------------------------------------------------
# The workflow's own steps
# --------------------------------------------------------------------------

def _job():
    yaml = pytest.importorskip("yaml")
    spec = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return spec["jobs"]["deploy-mcp"]


def _step(job, name):
    found = [s for s in job["steps"] if s.get("name") == name]
    assert len(found) == 1, [s.get("name") for s in job["steps"]]
    return found[0]


def _deploy_step(job):
    return _step(job, "Deploy to Vercel")


def _verify_step(job):
    return _step(job, "Verify the MCP server serves the committed data")


# --------------------------------------------------------------------------
# Scratch tree: fake CLI, fake server, traps
# --------------------------------------------------------------------------

FAKE_CLI = r'''#!@PYTHON@
import json, os, sys, time
root = os.environ["FAKE_ROOT"]
argv = sys.argv[1:]
token = os.environ.get("VERCEL_TOKEN", "")
with open(os.path.join(root, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps(argv) + "\n")
def violation(msg):
    with open(os.path.join(root, "violations.log"), "a") as fh:
        fh.write(msg + "\n")
sc = json.load(open(os.path.join(root, "scenario.json")))
waiting = argv[:1] == ["deploy"] and "--no-wait" not in argv
if not token:
    violation("CLI started without VERCEL_TOKEN in its environment")
if token and any(token in a for a in argv) and not waiting:
    violation("token on argv")
def land():
    json.dump({"index": sc["committed"]}, open(os.path.join(root, "served.json"), "w"))
def scope_ok():
    if "--scope" not in argv:
        return False
    return argv[argv.index("--scope") + 1] == os.environ.get("VERCEL_ORG_ID")
cmd = argv[0] if argv else ""
if cmd == "deploy":
    if waiting:
        # The pre-#94 step: the CLI waits, loses its connection, exits 1 with
        # nothing on stdout — and the remote build completes anyway.
        land()
        sys.stderr.write("Error: Connection lost while waiting for the build\n")
        sys.exit(1)
    if "--scope" in argv:
        violation("deploy carried --scope")
    d = sc.get("deploy", {})
    if d.get("hang"):
        time.sleep(60)
    if d.get("stderr"):
        sys.stderr.write(d["stderr"])
    if d.get("json") is not None:
        sys.stdout.write(json.dumps(d["json"]) + "\n")
    sys.exit(d.get("rc", 0))
if cmd == "inspect" and not scope_ok():
    violation("inspect without the right --scope")
    sys.stderr.write("Error: The specified scope does not exist\n")
    sys.exit(1)
if cmd == "list" and "--scope" in argv:
    violation("list carried --scope")
if cmd == "inspect":
    seq = sc.get("inspect", ["READY"])
    n_path = os.path.join(root, "inspect_n")
    n = int(open(n_path).read()) if os.path.exists(n_path) else 0
    open(n_path, "w").write(str(n + 1))
    item = seq[min(n, len(seq) - 1)]
    if item == "FAIL":
        sys.stderr.write("Error: fetch failed\n"); sys.exit(1)
    if item == "HANG":
        time.sleep(60)
    if item == "GARBAGE":
        sys.stdout.write("not json at all\n"); sys.exit(0)
    if item == "READY" and sc.get("land", True):
        land()
    sys.stdout.write(json.dumps({"id": argv[1], "url": "x.vercel.app",
                                 "readyState": item}) + "\n")
    sys.exit(1 if item in ("ERROR", "CANCELED") else 0)
if cmd == "list":
    metas = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a in ("-m", "--meta")]
    own = any(m.startswith("ghRunId=") for m in metas)
    status = argv[argv.index("--status") + 1] if "--status" in argv else None
    if own:
        val = sc.get("list_own", {"deployments": []})
    elif status is not None and "list_running" in sc:
        val = sc["list_running"]
    else:
        val = sc.get("list_prev", {"deployments": []})
    if val == "FAIL":
        sys.stderr.write("Error: fetch failed\n"); sys.exit(1)
    if isinstance(val, dict) and not own:
        # What the API does with -m and --status: filter server-side.
        deps = val.get("deployments", [])
        for m in metas:
            k, v = m.split("=", 1)
            deps = [d for d in deps if (d.get("meta") or {}).get(k) == v]
        if status is not None:
            deps = [d for d in deps if d.get("state") in status.split(",")]
        val = {**val, "deployments": deps}
    sys.stdout.write(json.dumps(val) + "\n")
    sys.exit(0)
violation("unexpected CLI call " + json.dumps(argv))
sys.exit(3)
'''

TRAP = """#!/bin/sh
echo "$0 $*" >> "{log}"
exit 99
"""


class _Server:
    def __init__(self, root):
        self.root = root
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                outer.hits += 1
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                served = json.loads((outer.root / "served.json").read_text())
                if served.get("down"):
                    self.send_response(503)
                    self.end_headers()
                    return
                listed = {"count": len(served["index"]),
                          "dates": [{"date": d, "threads": n}
                                    for d, n in served["index"].items()]}
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
                    "content": [{"type": "text",
                                 "text": json.dumps(listed)}]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/api/mcp"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _threads(index):
    out = {}
    for date, n in index.items():
        out[date] = [{"id": f"t{date}-{i}", "date": date} for i in range(n)]
    return out


@pytest.fixture
def tree(tmp_path):
    root = tmp_path
    server = _Server(root)
    (root / "scripts" / "pipeline").mkdir(parents=True)
    for name in ("__init__.py", "jsonio.py"):
        (root / "scripts" / "pipeline" / name).write_text(
            (REPO_ROOT / "scripts" / "pipeline" / name).read_text(
                encoding="utf-8"), encoding="utf-8")
    for name in ("mcp_deploy_status.py", "check_mcp_freshness.py"):
        text = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
        if name == "check_mcp_freshness.py":
            text, n = re.subn(r'DEFAULT_URL = "[^"]+"',
                              f'DEFAULT_URL = "{server.url}"', text)
            assert n == 1
            text, n = re.subn(r'("--sleep", type=float, default=)15\.0',
                              r"\g<1>0.01", text)
            assert n == 1
        (root / "scripts" / name).write_text(text, encoding="utf-8")
    threads = root / "data" / "threads"
    threads.mkdir(parents=True)
    for date, items in _threads(COMMITTED).items():
        (threads / f"{date}.json").write_text(json.dumps(items))
    (root / "apps" / "mcp").mkdir(parents=True)
    cli = root / "tools" / "vercel-cli" / "node_modules" / ".bin" / "vercel"
    cli.parent.mkdir(parents=True)
    cli.write_text(FAKE_CLI.replace("@PYTHON@", sys.executable))
    cli.chmod(cli.stat().st_mode | stat.S_IEXEC)
    trap = root / "trap"
    trap.mkdir()
    for name in ("npm", "npx", "yarn", "pnpm", "bun", "vercel"):
        p = trap / name
        p.write_text(TRAP.format(log=root / "trap.log"))
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    pybin = root / "pybin"
    pybin.mkdir()
    (pybin / "python3").symlink_to(sys.executable)
    (root / "rt").mkdir()
    yield root, server
    server.close()


def _list(*deps):
    return {"deployments": list(deps)}


def _dep(dep_id, state, age_hours, run="1000", attempt="1", tagged=True,
         ready_after_min=None):
    d = {"id": dep_id, "state": state, "target": "production",
         "createdAt": NOW_MS - int(age_hours * HOUR_MS)}
    if ready_after_min is not None:
        d["ready"] = d["createdAt"] + int(ready_after_min * 60 * 1000)
    if tagged:
        d["meta"] = {"ogDeploy": "mcp", "ghRunId": run, "ghRunAttempt": attempt}
    return d


def _run_job(tree, scenario, served=None, env=None, deploy_run=None):
    """Run Deploy, then Verify as GitHub would. Returns a result dict."""
    root, server = tree
    scenario = {"committed": COMMITTED, **scenario}
    (root / "scenario.json").write_text(json.dumps(scenario))
    (root / "served.json").write_text(json.dumps(
        served if served is not None else {"index": OLD_INDEX}))
    job = _job()
    deploy, verify = _deploy_step(job), _verify_step(job)
    out_file = root / "rt" / "github_output"
    out_file.write_text("")
    base = {
        "PATH": f"{root / 'trap'}:{root / 'pybin'}:/usr/bin:/bin",
        "HOME": str(root), "FAKE_ROOT": str(root),
        "GITHUB_WORKSPACE": str(root), "RUNNER_TEMP": str(root / "rt"),
        "GITHUB_OUTPUT": str(out_file), "GITHUB_RUN_ID": RUN_ID,
        "GITHUB_RUN_ATTEMPT": ATTEMPT,
        "MCP_DEPLOY_POLL_INTERVAL_SECONDS": "0.05",
        "MCP_DEPLOY_INSPECT_TIMEOUT_SECONDS": "3",
        # The helper drops the fraction of the deadline, so this leaves 2 to 3s.
        # Less, and a loaded machine cannot start one read before it ends.
        "MCP_DEPLOY_POLL_BUDGET_SECONDS": "3",
        "MCP_DEPLOY_CREATE_TIMEOUT_SECONDS": "5",
        "MCP_DEPLOY_LIST_TIMEOUT_SECONDS": "5",
        "MCP_DEPLOY_SNAPSHOT_TIMEOUT_SECONDS": "5",
    }
    step_env = {k: (TOKEN if k == "VERCEL_TOKEN" else str(v))
                for k, v in deploy["env"].items()}
    shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]
    run = deploy_run if deploy_run is not None else deploy["run"]
    d = subprocess.run(shell + [run], cwd=root / deploy["working-directory"],
                       env={**base, **step_env, **(env or {})},
                       capture_output=True, text=True, timeout=120)
    outputs = dict(line.split("=", 1)
                   for line in out_file.read_text().splitlines() if "=" in line)
    result = {"deploy_rc": d.returncode, "deploy_out": d.stdout + d.stderr,
              "outputs": outputs, "verify_rc": None, "verify_out": ""}
    # `if: steps.deploy.outputs.run_freshness != 'false'` on an otherwise
    # successful job (GitHub adds the implicit success()).
    if d.returncode == 0 and outputs.get("run_freshness", "") != "false":
        expr = verify["env"]["REQUIRE_INDEX_CHANGE"]
        assert expr == "${{ steps.deploy.outputs.require_index_change }}"
        v = subprocess.run(
            shell + [verify["run"]], cwd=root,
            env={**base, "REQUIRE_INDEX_CHANGE":
                 outputs.get("require_index_change", "")},
            capture_output=True, text=True, timeout=120)
        result["verify_rc"] = v.returncode
        result["verify_out"] = v.stdout + v.stderr
    result["green"] = d.returncode == 0 and result["verify_rc"] in (None, 0)
    result["calls"] = [json.loads(l) for l in
                       (root / "calls.jsonl").read_text().splitlines()] \
        if (root / "calls.jsonl").exists() else []
    result["all_out"] = result["deploy_out"] + result["verify_out"]
    violations = root / "violations.log"
    assert not violations.exists(), violations.read_text()
    assert not (root / "trap.log").exists(), (root / "trap.log").read_text()
    assert TOKEN not in result["all_out"], "the token reached the log"
    assert "still BUILDING" not in result["all_out"]
    return result


def _created(dep_id="dpl_new"):
    return {"deploy": {"rc": 0, "json": {
        "id": dep_id, "url": "https://x.vercel.app",
        "inspectorUrl": "https://vercel.com/i/x", "readyState": "QUEUED",
        "target": "production"}}}


# --------------------------------------------------------------------------
# The #94 case, and the revert check
# --------------------------------------------------------------------------

def test_a_deploy_that_lands_after_the_cli_would_have_given_up_is_green(tree):
    """THE case. The build sits in the queue and then lands. Before #94 the
    waiting CLI died first and the job went red over a server serving the new
    data. Revert the Deploy step to its pre-#94 shape and the fake CLI plays the
    old waiting deploy — connection lost, exit 1, deployment lands anyway — and
    this test fails on the `deploy_rc == 0` line: that is the false red."""
    r = _run_job(tree, {**_created(),
                        "inspect": ["QUEUED", "BUILDING", "BUILDING", "READY"]})
    assert r["deploy_rc"] == 0, (
        "a deployment that went READY was reported red:\n" + r["all_out"])
    assert r["outputs"]["state"] == "ready"
    assert r["verify_rc"] == 0, r["verify_out"]
    assert r["green"]
    root, server = tree
    assert server.hits >= 2, "the freshness check never asked the (fake) server"


LEGACY_STEP = '''set -e
if ! ../../tools/vercel-cli/node_modules/.bin/vercel deploy --prod --yes --token "$VERCEL_TOKEN"; then
  echo "::error::vercel deploy exited non-zero"
  exit 1
fi
'''


def test_the_pre_94_step_reds_the_same_landing(tree):
    """The contrast, kept so the fake is known to model the false red: the old
    shape, against the same scenario, is red although the deployment landed
    and the server serves the committed data."""
    r = _run_job(tree, {"inspect": ["READY"]}, deploy_run=LEGACY_STEP)
    root, _ = tree
    assert r["deploy_rc"] == 1
    assert json.loads((root / "served.json").read_text())["index"] == COMMITTED


# --------------------------------------------------------------------------
# Every row of the decision table
# --------------------------------------------------------------------------

def test_ready_but_the_server_disagrees_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["READY"], "land": False})
    assert r["deploy_rc"] == 0 and r["verify_rc"] == 1 and not r["green"]


def test_error_is_red_and_names_the_state(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING", "ERROR"]})
    assert r["deploy_rc"] == 1 and r["verify_rc"] is None
    assert "dpl_new" in r["deploy_out"] and "readyState ERROR" in r["deploy_out"]
    assert "Project not found" not in r["deploy_out"]


def test_canceled_and_the_server_still_disagrees_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["CANCELED"]},
                 served={"index": OLD_INDEX})
    assert r["outputs"]["require_index_change"] == "true"
    assert r["verify_rc"] == 1 and not r["green"]
    assert "may mean it has not landed" in r["verify_out"]


def test_canceled_but_the_counts_moved_to_the_committed_ones_is_green(tree):
    """A newer deployment (not this one) may be serving the data: green, with a
    warning that says which deployment serves it is unconfirmed."""
    r = _run_job(tree, {**_created(), "inspect": ["CANCELED"]},
                 served={"index": OLD_INDEX})
    root, _ = tree
    (root / "served.json").write_text(json.dumps({"index": COMMITTED}))
    r = _rerun_verify(tree, r)
    assert r["verify_rc"] == 0 and "::warning::" in r["verify_out"]


def test_canceled_while_counts_did_not_move_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["CANCELED"]},
                 served={"index": COMMITTED})
    assert r["verify_rc"] == 1 and not r["green"]
    assert "not evidence that this deployment landed" in r["verify_out"]


def test_pending_at_the_budget_is_green_with_a_warning(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"]})
    assert r["deploy_rc"] == 0 and r["verify_rc"] is None and r["green"]
    assert r["outputs"]["state"] == "pending"
    assert r["outputs"]["run_freshness"] == "false"
    warn = [l for l in r["deploy_out"].splitlines() if l.startswith("::warning::")]
    assert any("UNCONFIRMED" in l and "the last successful read" in l
               for l in warn), r["deploy_out"]


def test_pending_after_a_ready_previous_is_green(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"],
                        "list_prev": _list(_dep("dpl_old", "READY", 24))})
    assert r["green"]


def test_two_unverified_mornings_in_a_row_are_red(tree):
    """Gate3 (Claude review): on a pending morning the served data is not
    compared. If the previous run was pending too (its deployment became READY
    only after the polling budget), nothing has compared it for two runs: the
    #85 failure would be invisible for as long as the queue stays slow."""
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"],
                        "list_prev": _list(_dep("dpl_old", "READY", 24,
                                                ready_after_min=40))})
    assert r["deploy_rc"] == 1
    assert "two runs in a row" in r["deploy_out"]
    assert "not that the server is stale" in r["deploy_out"]


def test_one_slow_read_at_the_end_does_not_turn_building_into_unknown(tree):
    """Gate3 (Claude review): BUILDING, then a read that hangs to the end of
    the budget. That BUILDING is stale by then; read again before deciding,
    or a still-building deploy goes to the served-data judge and reds."""
    r = _run_job(tree, {**_created(),
                        "inspect": ["BUILDING", "HANG", "HANG", "BUILDING"]},
                 # The helper drops the fraction of the deadline: 3 leaves 2 to 3s,
                 # enough for the first read, and two hangs still reach its end.
                 env={"MCP_DEPLOY_INSPECT_TIMEOUT_SECONDS": "1.5",
                      "MCP_DEPLOY_POLL_BUDGET_SECONDS": "3"})
    assert r["outputs"]["state"] == "pending", r["deploy_out"]
    assert r["green"]


def test_pending_after_a_failed_previous_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"],
                        "list_prev": _list(_dep("dpl_old", "ERROR", 24))})
    assert r["deploy_rc"] == 1 and not r["green"]
    assert "dpl_old" in r["deploy_out"]


def test_pending_after_a_stuck_previous_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"],
                        "list_prev": _list(_dep("dpl_old", "BUILDING", 21))})
    assert r["deploy_rc"] == 1 and "20 hours" in r["deploy_out"]


def test_pending_when_the_previous_cannot_be_read_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"],
                        "list_prev": "FAIL"})
    assert r["deploy_rc"] == 1
    assert "could not be read" in r["deploy_out"]


def test_ready_after_a_failed_previous_is_left_to_freshness(tree):
    r = _run_job(tree, {**_created(), "inspect": ["READY"],
                        "list_prev": _list(_dep("dpl_old", "ERROR", 24))})
    assert r["green"], r["all_out"]


STALE = {"MCP_DEPLOY_INSPECT_TIMEOUT_SECONDS": "0.3",
         "MCP_DEPLOY_POLL_BUDGET_SECONDS": "2"}


def test_a_stale_building_read_is_unknown_not_pending(tree):
    """BUILDING once, then every read fails until the deadline: that BUILDING
    says nothing about now, so it is `unknown` and the served data decides."""
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING", "FAIL"]},
                 env=STALE)
    assert r["outputs"]["state"] == "unknown"
    assert r["outputs"]["require_index_change"] == "true"
    assert r["verify_rc"] == 1  # the server still serves OLD_INDEX


@pytest.mark.parametrize("item", ["FAIL", "GARBAGE", "SOMETHING_NEW"])
def test_never_reading_a_state_is_red_and_stops_early(tree, item):
    """Not one successful read: the CLI or its configuration cannot answer. Left
    to the served data this would be a quiet warning on every morning the
    counts moved, with the previous-deployment follow-up silently off."""
    start = time.monotonic()
    r = _run_job(tree, {**_created(), "inspect": [item]},
                 env={"MCP_DEPLOY_POLL_BUDGET_SECONDS": "30"})
    assert time.monotonic() - start < 20, "it waited out the budget"
    assert r["outputs"]["state"] == "unreadable"
    assert r["deploy_rc"] == 1 and r["verify_rc"] is None
    assert "--scope" in r["deploy_out"]
    if item == "FAIL":
        assert "Error: fetch failed" in r["deploy_out"]


def test_unknown_but_the_counts_moved_to_the_committed_ones_is_green(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING", "FAIL"]},
                 served={"index": OLD_INDEX}, env=STALE)
    assert r["outputs"]["state"] == "unknown"
    root, _ = tree
    # Something else (the real deployment) lands while we cannot read it.
    (root / "served.json").write_text(json.dumps({"index": COMMITTED}))
    r = _rerun_verify(tree, r)
    assert r["verify_rc"] == 0, r["verify_out"]
    assert "::warning::" in r["verify_out"]


def _rerun_verify(tree, r):
    root, _ = tree
    verify = _verify_step(_job())
    v = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c",
         verify["run"]], cwd=root,
        env={"PATH": f"{root / 'pybin'}:/usr/bin:/bin",
             "RUNNER_TEMP": str(root / "rt"),
             "REQUIRE_INDEX_CHANGE": r["outputs"]["require_index_change"]},
        capture_output=True, text=True, timeout=120)
    return {**r, "verify_rc": v.returncode, "verify_out": v.stdout + v.stderr}


def test_unknown_with_counts_that_never_moved_is_red(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING", "FAIL"]},
                 served={"index": COMMITTED}, env=STALE)
    assert r["verify_rc"] == 1
    assert "not evidence that this deployment landed" in r["verify_out"]


def test_judge_names_a_failed_previous(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING", "FAIL"],
                        "list_prev": _list(_dep("dpl_old", "ERROR", 24))},
                 served={"index": COMMITTED}, env=STALE)
    assert r["verify_rc"] == 1 and "dpl_old" in r["verify_out"]


def test_no_id_but_this_runs_deployment_is_listed(tree):
    """The create call lost its output; the run-tagged list finds it."""
    r = _run_job(tree, {"deploy": {"rc": 1, "json": None},
                        "list_own": _list(_dep("dpl_found", "BUILDING", 0,
                                               run=RUN_ID, attempt=ATTEMPT)),
                        "inspect": ["READY"]})
    assert r["green"], r["all_out"]
    assert ["inspect", "dpl_found", "--json", "--scope",
            "team_3NsOtiHzlY5xjLpmjw9PAOE7"] in r["calls"]
    assert sum(1 for c in r["calls"] if c[:1] == ["deploy"]) == 1, (
        "a lost create must never be retried")


@pytest.mark.parametrize("listed,phrase", [
    (_list(), "no deployment tagged with this run id"),
    (_list(_dep("a", "READY", 0, run=RUN_ID), _dep("b", "READY", 0, run=RUN_ID)),
     "ambiguous"),
    ("FAIL", "could not be read either"),
])
def test_no_id_and_no_single_listed_deployment_is_red(tree, listed, phrase):
    r = _run_job(tree, {"deploy": {"rc": 1, "json": None}, "list_own": listed})
    assert r["deploy_rc"] == 1 and r["verify_rc"] is None
    assert phrase in r["deploy_out"]
    assert "UNCONFIRMED" in r["deploy_out"]
    assert "not evidence that none was" in r["deploy_out"]
    assert "Project not found" not in r["deploy_out"]


def test_project_not_found_guidance_only_when_the_cli_said_so(tree):
    r = _run_job(tree, {"deploy": {"rc": 1, "json": None,
                                   "stderr": "Error: Project not found\n"}})
    assert "TEAM that owns open-gikai-mcp" in r["deploy_out"]


def test_a_nonzero_create_that_printed_an_id_is_followed(tree):
    r = _run_job(tree, {"deploy": {"rc": 1, "json": {
        "status": "error", "deployment": {"id": "dpl_nested"}}},
        "inspect": ["READY"]})
    assert r["green"], r["all_out"]


def test_a_hanging_create_is_stopped_and_the_list_consulted(tree):
    r = _run_job(tree, {"deploy": {"hang": True},
                        "list_own": _list(_dep("dpl_found", "READY", 0,
                                               run=RUN_ID, attempt=ATTEMPT)),
                        "inspect": ["READY"]},
                 # The first read is READY, so a wide budget costs no time,
                 # and two processes have to start before it.
                 env={"MCP_DEPLOY_CREATE_TIMEOUT_SECONDS": "0.5",
                      "MCP_DEPLOY_POLL_BUDGET_SECONDS": "20"})
    assert r["green"], r["all_out"]


def test_a_hanging_inspect_does_not_overrun_the_deadline(tree):
    start = time.monotonic()
    r = _run_job(tree, {**_created(), "inspect": ["HANG"]},
                 env={"MCP_DEPLOY_INSPECT_TIMEOUT_SECONDS": "30",
                      "MCP_DEPLOY_POLL_BUDGET_SECONDS": "1"})
    assert time.monotonic() - start < 20
    assert r["outputs"]["state"] == "unreadable"


def test_the_job_start_pulls_the_deadline_in(tree):
    """53 minutes after the job's first step, whatever is left of our own 35."""
    start = time.monotonic()
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"]},
                 env={"MCP_DEPLOY_POLL_BUDGET_SECONDS": "60",
                      # int() drops up to a second, so "101" could leave no time
                      # to create the deployment at all. 4 to 5 seconds are left.
                      "MCP_JOB_STARTED_EPOCH": str(int(time.time()) - 100),
                      "MCP_DEPLOY_JOB_DEADLINE_SECONDS": "105"})
    assert time.monotonic() - start < 20
    assert r["outputs"]["state"] == "pending"


def test_verify_without_outputs_fails_closed(tree):
    """A helper that exited 0 having written nothing (it cannot, today) must
    not turn into a green skip: Verify runs, and with no outputs the count
    match goes through `judge`, which refuses an unchanged index."""
    root, _ = tree
    (root / "served.json").write_text(json.dumps({"index": COMMITTED}))
    (root / "rt" / "mcp-pre-index.json").write_text(
        json.dumps({"status": "ok", "index": COMMITTED}))
    r = _rerun_verify(tree, {"outputs": {"require_index_change": ""}})
    assert r["verify_rc"] == 1, r["verify_out"]


def test_an_empty_token_starts_no_cli(tree):
    root, _ = tree
    (root / "scenario.json").write_text("{}")
    job = _job()
    deploy = _deploy_step(job)
    env = {"PATH": f"{root / 'trap'}:{root / 'pybin'}:/usr/bin:/bin",
           "FAKE_ROOT": str(root), "GITHUB_WORKSPACE": str(root),
           "RUNNER_TEMP": str(root / "rt"), "VERCEL_TOKEN": "",
           "VERCEL_ORG_ID": "x"}
    p = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail",
                        "-c", deploy["run"]], cwd=root / "apps" / "mcp",
                       env=env, capture_output=True, text=True, timeout=60)
    assert p.returncode == 1 and "VERCEL_TOKEN is not set" in p.stdout
    assert not (root / "calls.jsonl").exists()


def test_every_cli_call_is_scoped_and_the_deploy_is_tagged(tree):
    r = _run_job(tree, {**_created(), "inspect": ["READY"]})
    deploys = [c for c in r["calls"] if c[:1] == ["deploy"]]
    assert len(deploys) == 1
    d = deploys[0]
    assert d[:2] == ["deploy", "--prod"] and "--no-wait" in d and "--json" in d
    metas = {d[i + 1] for i, a in enumerate(d[:-1]) if a == "--meta"}
    until = [m for m in metas if m.startswith("ogPollUntil=")]
    assert len(until) == 1 and int(until[0].split("=")[1]) > 0
    assert metas - set(until) == {"ogDeploy=mcp", f"ghRunId={RUN_ID}",
                                  f"ghRunAttempt={ATTEMPT}"}
    lists = [c for c in r["calls"] if c[:1] == ["list"]]
    assert all("ogDeploy=mcp" in c for c in lists[:2]), lists
    assert any("--status" in c for c in lists), lists
    assert any(c[:1] == ["list"] for c in r["calls"])
    assert all("--scope" in c for c in r["calls"] if c[:1] == ["inspect"])
    assert not any("--scope" in c for c in r["calls"] if c[:1] != ["inspect"])


# --------------------------------------------------------------------------
# Wiring and budgets
# --------------------------------------------------------------------------

def _minutes(value):
    return float(value) * 60


def test_the_budgets_fit_inside_the_timeouts():
    """A job that runs past `timeout-minutes` concludes `cancelled`, which is
    reported nowhere, so the helper's own decision must always come first."""
    job = _job()
    deploy = _deploy_step(job)
    saved = {k: os.environ.pop(k) for k in list(os.environ)
             if k.startswith("MCP_DEPLOY_")}
    try:
        b = mds.Budget()
    finally:
        os.environ.update(saved)
    # Every CLI call is clamped to the step deadline, so the helper ends by
    # then plus one call's overrun at most (a timeout fires on the clamp).
    assert (b.step_deadline + b.inspect_timeout
            < _minutes(deploy["timeout-minutes"])), b.step_deadline
    freshness_worst = 6 * 30 + 5 * 15
    assert (b.job_deadline + b.inspect_timeout + freshness_worst + 60
            < _minutes(job["timeout-minutes"]))


def test_the_job_start_is_recorded_before_anything_else():
    steps = _job()["steps"]
    assert "MCP_JOB_STARTED_EPOCH" in str(steps[0].get("run", ""))
    assert "GITHUB_ENV" in steps[0]["run"] and "secrets" not in str(steps[0])


def test_python_is_set_up_before_the_deploy_runs_it():
    steps = _job()["steps"]
    setup = [i for i, s in enumerate(steps)
             if str(s.get("uses", "")).startswith("actions/setup-python")]
    deploy = steps.index(_deploy_step(_job()))
    assert setup and setup[0] < deploy


def test_verify_fails_closed_when_the_deploy_says_nothing():
    verify = _verify_step(_job())
    assert verify["if"] == "${{ steps.deploy.outputs.run_freshness != 'false' }}"
    assert "continue-on-error" not in verify
    assert _deploy_step(_job())["id"] == "deploy"


def test_a_timeout_is_still_not_reported_as_a_deploy_failure():
    """The notifier's condition is unchanged by #94: only `failure`."""
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    cond = jobs["notify-downstream-failure"]["if"]
    assert "needs.deploy-mcp.result == 'failure'" in cond
    assert "needs.deploy-mcp.result == 'cancelled'" not in cond


# --------------------------------------------------------------------------
# The pure parts
# --------------------------------------------------------------------------

def test_parse_deployment_reads_both_shapes():
    assert mds.parse_deployment('{"id": "a"}')["id"] == "a"
    assert mds.parse_deployment('{"deployment": {"id": "b"}}')["id"] == "b"
    assert mds.parse_deployment('noise\n{"id": "c"}\n')["id"] == "c"
    for bad in ("", "{}", '{"id": ""}', "[1]", "garbage"):
        assert mds.parse_deployment(bad) is None


def test_inspect_states_are_read_regardless_of_exit_code():
    assert mds.parse_ready_state('{"readyState": "ERROR"}') == "ERROR"
    assert mds.parse_ready_state('{"readyState": "NEW"}') is None
    assert mds.parse_ready_state('{"state": "READY"}') is None  # list's field


NOW = NOW_MS / 1000.0


@pytest.mark.parametrize("entries,verdict", [
    ([], "none"),
    ([_dep("x", "READY", 0, tagged=False)], "none"),
    ([_dep("p", "READY", 24)], "ok"),
    ([_dep("p", "ERROR", 24), _dep("q", "READY", 2, tagged=False)], "ok"),
    ([_dep("p", "ERROR", 24), _dep("q", "READY", 30, tagged=False)], "failed"),
    ([_dep("p", "CANCELED", 24)], "failed"),
    ([_dep("p", "BUILDING", 20)], "stuck"),
    ([_dep("p", "QUEUED", 19.9)], "unverified"),
    ([_dep("p", "READY", 24, ready_after_min=10)], "ok"),
    ([_dep("p", "READY", 24, ready_after_min=40)], "unverified"),
    ([_dep("p", "WEIRD", 1)], "unread"),
    ([{**_dep("p", "READY", 1), "createdAt": None}], "unread"),
    ([_dep("own", "ERROR", 0, run=RUN_ID, attempt=ATTEMPT)], "none"),
    ([_dep("old", "ERROR", 48), _dep("new", "READY", 24)], "ok"),
    ([_dep("hidden", "BUILDING", 30), _dep("new", "READY", 2)], "stuck"),
])
def test_classify_previous(entries, verdict):
    got = mds.classify_previous(json.dumps(_list(*entries)), RUN_ID, ATTEMPT,
                                NOW, 72000)
    assert got["verdict"] == verdict, got


def test_unverified_reads_when_its_own_run_stopped_polling():
    """Gate3 r2 (codex): a run whose setup ate 30 minutes polled for ~23, not
    35. A deployment READY 25 minutes in was not seen by it, and the next
    pending morning must count it as unverified. The run records when it
    stopped (`ogPollUntil`) instead of the next run assuming 35 minutes."""
    dep = _dep("p", "READY", 24, ready_after_min=25)
    dep["meta"]["ogPollUntil"] = str(int(dep["createdAt"] / 1000 + 23 * 60))
    got = mds.classify_previous(json.dumps(_list(dep)), RUN_ID, ATTEMPT, NOW,
                                72000, unverified_after=2100)
    assert got["verdict"] == "unverified", got
    dep["meta"]["ogPollUntil"] = str(int(dep["createdAt"] / 1000 + 30 * 60))
    got = mds.classify_previous(json.dumps(_list(dep)), RUN_ID, ATTEMPT, NOW,
                                72000, unverified_after=2100)
    assert got["verdict"] == "ok", got


def test_a_stuck_build_past_the_page_is_still_found():
    """Gate3 r2 (codex): the main list is one page, and a READY in it resolves
    older failures but not an older build still running. The stuck check
    reads the in-progress list, which is complete — or `unread`."""
    page = _list(_dep("r", "READY", 1), _dep("e", "ERROR", 2))
    running = _list(_dep("old", "BUILDING", 900))
    got = mds.classify_previous(json.dumps(page), RUN_ID, ATTEMPT, NOW, 72000,
                                limit=2, in_progress_json=json.dumps(running))
    assert got["verdict"] == "stuck" and got["id"] == "old", got
    full = _list(*[_dep(f"b{i}", "BUILDING", 1) for i in range(2)])
    got = mds.classify_previous(json.dumps(page), RUN_ID, ATTEMPT, NOW, 72000,
                                limit=2, in_progress_json=json.dumps(full))
    assert got["verdict"] == "unread", got
    got = mds.classify_previous(json.dumps(page), RUN_ID, ATTEMPT, NOW, 72000,
                                limit=2, in_progress_json="")
    assert got["verdict"] == "unread", got


def test_a_failed_in_progress_list_reds_a_pending_morning(tree):
    r = _run_job(tree, {**_created(), "inspect": ["BUILDING"],
                        "list_prev": _list(_dep("dpl_old", "READY", 24)),
                        "list_running": "FAIL"})
    assert r["deploy_rc"] == 1, r["deploy_out"]


def test_an_older_failure_is_not_hidden_by_a_newer_pending():
    """Gate3 (codex): A ends ERROR after its budget, B is still building on the
    next morning (B's run reds on A), and on the third morning C is building
    too. The newest tagged deployment is B, pending — but A is still
    unresolved: no READY came after it. Looking at the newest entry alone made
    that third morning green."""
    got = mds.classify_previous(json.dumps(_list(
        _dep("B", "BUILDING", 2, run="2"), _dep("A", "ERROR", 26, run="1"),
        _dep("old", "READY", 50, run="0"))), RUN_ID, ATTEMPT, NOW, 72000)
    assert got["verdict"] == "failed" and got["id"] == "A", got


def test_a_cut_short_list_without_a_ready_is_unread_not_none():
    """Gate3 (codex): the list is one page. When it is full and holds no READY,
    a tagged failure may sit just past it — `none` would make a pending
    morning green over it."""
    untagged = [_dep(f"u{i}", "BUILDING", 1 + i / 100, tagged=False)
                for i in range(3)]
    got = mds.classify_previous(json.dumps(_list(*untagged)), RUN_ID, ATTEMPT,
                                NOW, 72000, limit=3)
    assert got["verdict"] == "unread", got
    paged = {**_list(untagged[0]), "pagination": {"next": 123}}
    got = mds.classify_previous(json.dumps(paged), RUN_ID, ATTEMPT, NOW, 72000)
    assert got["verdict"] == "unread", got
    # A READY inside the page resolves everything older than it.
    got = mds.classify_previous(json.dumps(_list(
        _dep("r", "READY", 1, tagged=False), *untagged)), RUN_ID, ATTEMPT,
        NOW, 72000, limit=4)
    assert got["verdict"] == "none", got


def test_classify_previous_unreadable_list():
    assert mds.classify_previous(None, RUN_ID, ATTEMPT, NOW, 1)["verdict"] == "unread"
    assert mds.classify_previous("{}", RUN_ID, ATTEMPT, NOW, 1)["verdict"] == "unread"


def test_settle_takes_only_a_fresh_in_progress_read():
    b = mds.Budget.__new__(mds.Budget)
    b.poll_interval, b.inspect_timeout = 15, 30
    assert mds.settle(None, 100, b) == "unknown"
    assert mds.settle((100, "READY"), 9999, b) == "READY"
    assert mds.settle((100, "BUILDING"), 145, b) == "pending"
    assert mds.settle((100, "BUILDING"), 146, b) == "unknown"


@pytest.mark.parametrize("current,prev,expected", [
    ("READY", "failed", (0, True, False)),
    ("ERROR", "ok", (1, False, False)),
    ("CANCELED", "ok", (0, True, True)),
    ("CANCELED", "failed", (0, True, True)),
    ("pending", "none", (0, False, False)),
    ("pending", "ok", (0, False, False)),
    ("pending", "unverified", (1, False, False)),
    ("pending", "failed", (1, False, False)),
    ("pending", "stuck", (1, False, False)),
    ("pending", "unread", (1, False, False)),
    ("unknown", "ok", (0, True, True)),
    ("unreadable", "ok", (1, False, False)),
    ("unconfirmed", "ok", (1, False, False)),
])
def test_decide(current, prev, expected):
    assert mds.decide(current, prev) == expected


def test_judge_three_branches():
    ok_pre = {"status": "ok", "index": OLD_INDEX}
    assert mds.judge(1, ok_pre, COMMITTED)[0] == 1
    assert mds.judge(0, ok_pre, COMMITTED)[0] == 0
    assert mds.judge(0, {"status": "ok", "index": COMMITTED}, COMMITTED)[0] == 1
    assert mds.judge(0, {"status": "unanswered"}, COMMITTED)[0] == 1


@pytest.mark.parametrize("argv,ok", [
    (["deploy", "--prod", "--no-wait", "--json", "--meta", "ogDeploy=mcp",
      "--meta", "ghRunId=1", "--meta", "ghRunAttempt=1"], True),
    (["deploy", "--prod", "--json", "--meta", "ogDeploy=mcp",
      "--meta", "ghRunId=1", "--meta", "ghRunAttempt=1"], False),
    (["deploy", "--prod", "--no-wait", "--json", "--token", "x",
      "--meta", "ogDeploy=mcp", "--meta", "ghRunId=1",
      "--meta", "ghRunAttempt=1"], False),
    (["deploy", "--prod", "--no-wait", "--json", "--scope", "t",
      "--meta", "ogDeploy=mcp", "--meta", "ghRunId=1",
      "--meta", "ghRunAttempt=1"], False),
    (["deploy", "--prod", "--no-wait", "--json"], False),
])
def test_the_helper_refuses_a_deploy_it_cannot_vouch_for(argv, ok):
    assert (mds._required_deploy_argv_problem(argv) is None) == ok
