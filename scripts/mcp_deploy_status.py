#!/usr/bin/env python3
"""Deploy the MCP server and decide the outcome from the deployment's own state.

#94. `deploy-mcp` used to run `vercel deploy --prod` (which waits for the remote
build) and turn any non-zero exit into a red job. Killing or losing the CLI does
not stop the remote build, so a deploy that landed after our wait — or after
the CLI lost its connection — was reported red while the MCP server was serving
the new data: a false red, which in this repo costs as much as a silent failure
because it is how alarms get switched off.

So the success of a deploy is no longer inferred from how long our CLI waited:

* `run` creates the deployment with `--no-wait` and asks Vercel for its
  `readyState` until it is terminal or our budget ends. A deployment still in
  progress at the end of the budget is NOT a failure: the step stays green with
  a warning, and the next run of this job reads that deployment's final state.
* Every deployment is tagged (`--meta ogDeploy=mcp`, run id, attempt), so the
  next run can find them in `vercel list` and red if one ended ERROR/CANCELED
  with no newer tagged READY, or has been in progress for 20 hours — or, on a
  morning that is itself pending, if the previous one was unverified too (READY
  only after its own run stopped polling): the served data was then compared
  on neither.
  Vercel's own deployment list is the record; nothing is stored in the repo.
* If not one read of the state succeeds (`unreadable`), the job is red: the CLI
  or its configuration cannot answer, and nothing else could follow up on the
  previous deployment either.
* When the deployment was CANCELED, or its last in-progress read went stale
  (`unknown`), the served data decides, and a
  count match only counts if the counts were different before the deploy —
  otherwise a match is not evidence that this deployment landed (`judge`).

Every annotation names only what was observed: a deployment id, the
`readyState` read at a stated time, the inspector URL. "Still building" is
never said; "the last successful read at <time> was BUILDING" is.

The token is never on an argv: the CLI reads `VERCEL_TOKEN` from the
environment this process inherits, and argv is never printed.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_mcp_freshness as freshness  # noqa: E402
from pipeline.jsonio import write_json_atomic  # noqa: E402

IN_PROGRESS = ("QUEUED", "BUILDING", "INITIALIZING")
TERMINAL = ("READY", "ERROR", "CANCELED")
KNOWN = IN_PROGRESS + TERMINAL

META_KEY = "ogDeploy"
META_VALUE = "mcp"

# Exit code for a malformed invocation of this helper: a defect in the
# workflow, never a statement about Vercel.
EXIT_USAGE = 2


def _env_seconds(name, default):
    value = os.environ.get(name)
    if value is None or value == "":
        return float(default)
    return float(value)


class Budget:
    """Every limit in one place, overridable so tests run in seconds."""

    def __init__(self):
        self.create_timeout = _env_seconds("MCP_DEPLOY_CREATE_TIMEOUT_SECONDS", 300)
        self.poll_budget = _env_seconds("MCP_DEPLOY_POLL_BUDGET_SECONDS", 2100)
        self.poll_interval = _env_seconds("MCP_DEPLOY_POLL_INTERVAL_SECONDS", 15)
        self.inspect_timeout = _env_seconds("MCP_DEPLOY_INSPECT_TIMEOUT_SECONDS", 30)
        self.list_timeout = _env_seconds("MCP_DEPLOY_LIST_TIMEOUT_SECONDS", 60)
        self.stuck_after = _env_seconds("MCP_DEPLOY_STUCK_AFTER_SECONDS", 72000)
        # 60-minute job timeout minus the freshness check's worst case (~4m15s:
        # 6 x 30s HTTP + 5 x 15s sleep) minus 2 minutes of slack.
        self.job_deadline = _env_seconds("MCP_DEPLOY_JOB_DEADLINE_SECONDS", 3180)
        self.snapshot_timeout = _env_seconds("MCP_DEPLOY_SNAPSHOT_TIMEOUT_SECONDS", 30)
        # The Deploy step's own `timeout-minutes` (50) minus 2 minutes: the
        # helper's three list reads, the create and the polling all fit under
        # it, so a slow list cannot push the step into a `cancelled`.
        self.step_deadline = _env_seconds("MCP_DEPLOY_STEP_DEADLINE_SECONDS", 2880)

    def deadline(self, poll_start, job_started_epoch):
        """When polling must stop: our own budget, or the job's, whichever is
        sooner. The job's start is recorded by the job's first step (before checkout);
        without it (a local run) only our own budget applies."""
        own = poll_start + self.poll_budget
        if job_started_epoch is None:
            return own
        return min(own, job_started_epoch + self.job_deadline)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _load_json_object(text):
    """The CLI's JSON answer, or None. Its stdout is meant to hold only the JSON
    document, but a stray line before it must not turn a readable answer into a
    read failure, so the outermost braces are tried as a fallback."""
    text = (text or "").strip()
    if not text:
        return None
    candidates = [text]
    first, last = text.find("{"), text.rfind("}")
    if 0 <= first < last:
        candidates.append(text[first:last + 1])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def parse_deployment(stdout):
    """`{id, url, inspectorUrl, readyState}` from `deploy --json`, or None.

    Two shapes: the plain object, and the one nested under `deployment` that the
    CLI prints when it decides it is talking to an agent."""
    obj = _load_json_object(stdout)
    if obj is None:
        return None
    if isinstance(obj.get("deployment"), dict):
        obj = obj["deployment"]
    dep_id = obj.get("id")
    if not isinstance(dep_id, str) or not dep_id.strip():
        return None
    return {"id": dep_id.strip(), "url": obj.get("url"),
            "inspectorUrl": obj.get("inspectorUrl"),
            "readyState": obj.get("readyState")}


def parse_ready_state(stdout):
    """The `readyState` from `inspect --json`, or None if it is not one of the
    six states this helper knows. An unknown state is a read failure, never a
    guess in either direction."""
    obj = _load_json_object(stdout)
    if obj is None:
        return None
    state = obj.get("readyState")
    return state if state in KNOWN else None


def _list_entries(list_json):
    obj = _load_json_object(list_json)
    if obj is None or not isinstance(obj.get("deployments"), list):
        return None
    return [d for d in obj["deployments"] if isinstance(d, dict)]


def _created(dep):
    created = dep.get("createdAt")
    if isinstance(created, (int, float)) and not isinstance(created, bool):
        return created / 1000.0
    return None


def _is_ours(dep):
    meta = dep.get("meta")
    return isinstance(meta, dict) and meta.get(META_KEY) == META_VALUE


def find_own(list_json, run_id, attempt):
    """Ids of the deployments this very run/attempt created, from a meta-filtered
    `list`. None when the list could not be read."""
    entries = _list_entries(list_json)
    if entries is None:
        return None
    found = []
    for dep in entries:
        meta = dep.get("meta") if isinstance(dep.get("meta"), dict) else {}
        if (_is_ours(dep) and meta.get("ghRunId") == run_id
                and meta.get("ghRunAttempt") == attempt
                and isinstance(dep.get("id"), str) and dep["id"]):
            found.append(dep["id"])
    return found


LIST_LIMIT = 100  # the CLI's maximum page size


def _truncated(list_json, entries, limit):
    obj = _load_json_object(list_json) or {}
    page = obj.get("pagination")
    return len(entries) >= limit or bool(isinstance(page, dict) and page.get("next"))


POLL_UNTIL_KEY = "ogPollUntil"
IN_PROGRESS_STATUS = ",".join(sorted(IN_PROGRESS))


def classify_previous(list_json, run_id, attempt, now, stuck_after,
                      limit=LIST_LIMIT, unverified_after=2100,
                      in_progress_json=None, unverified_slack=45):
    """What became of the deployments EARLIER runs tagged.

    Returns `{"verdict": ..., ...}` with verdict one of
    none / ok / failed / stuck / unverified / unread.
    `unverified`: its own run was a pending morning (it was still in progress
    then, or became READY only after the polling budget), so the served data
    was not compared for it.

    Not only the newest one (Gate3 review): a tagged ERROR/CANCELED is resolved
    only by a production READY created after it, so every tagged failure newer
    than the newest READY in the list is unresolved — however many in-progress
    deployments came after it. And the list is one page: when it was cut short
    and holds no READY at all, what lies beyond it is unknown, so that is
    `unread`, never `none`. A failure older than the page's newest READY is
    resolved whatever the page holds, so a page with a READY in it is enough.

    `stuck` is not like that: a READY does not resolve an older build that is
    still running (it can still finish and take the production alias). So the
    stuck check reads `in_progress_json` — the tagged deployments in an
    in-progress state, all of them — and a cut-short one is `unread`. Without
    it (the pure tests) the main list stands in.

    `unverified` reads `ogPollUntil`, the moment that deployment's own run
    stopped polling, which the helper records on the deployment when it creates
    it. A READY later than that minus `unverified_slack` (one poll interval and
    one inspect: a READY just before the end may not have been read) was not
    seen by its run. Without the tag (deployments from before it existed) the
    polling budget from creation stands in.
    """
    entries = _list_entries(list_json)
    if entries is None:
        return {"verdict": "unread", "why": "the deployment list could not be read"}
    if any(_created(d) is None for d in entries):
        return {"verdict": "unread",
                "why": "a deployment in the list has no readable createdAt"}

    def _info(dep):
        info = {"id": dep.get("id"), "state": dep.get("state"),
                "created": _iso(_created(dep)),
                "run": (dep.get("meta") or {}).get("ghRunId")}
        ready = dep.get("ready")
        if isinstance(ready, (int, float)) and not isinstance(ready, bool):
            info["ready_after_seconds"] = ready / 1000.0 - _created(dep)
        return info

    tagged = []
    for dep in entries:
        if not _is_ours(dep):
            continue
        meta = dep["meta"]
        if meta.get("ghRunId") == run_id and meta.get("ghRunAttempt") == attempt:
            continue
        tagged.append(dep)
    in_progress = None
    if in_progress_json is not None:
        in_progress = _list_entries(in_progress_json)
        if in_progress is None:
            return {"verdict": "unread",
                    "why": "the list of deployments in progress could not be read"}
        if any(_created(d) is None for d in in_progress):
            return {"verdict": "unread", "why": "a deployment in progress has "
                                                "no readable createdAt"}
        if _truncated(in_progress_json, in_progress, limit):
            return {"verdict": "unread",
                    "why": (f"{len(in_progress)} tagged deployments are in "
                            f"progress, and the list goes on past them")}
    readies = [_created(d) for d in entries if d.get("state") == "READY"]
    newest_ready = max(readies) if readies else None
    if newest_ready is None and _truncated(list_json, entries, limit):
        return {"verdict": "unread",
                "why": (f"the newest {len(entries)} production deployments hold "
                        f"no READY one, and the list goes on past them")}
    if not tagged:
        return {"verdict": "none"}

    unresolved = [d for d in tagged
                  if d.get("state") in ("ERROR", "CANCELED")
                  and (newest_ready is None or _created(d) > newest_ready)]
    if unresolved:
        return {"verdict": "failed", **_info(max(unresolved, key=_created))}
    # A stale build hiding behind a newer one (say a manual re-run in between)
    # is still a deploy nobody saw finish, so it is looked for in the whole
    # list, not only in the newest entry.
    candidates = tagged if in_progress is None else [
        d for d in in_progress if _is_ours(d) and not (
            d["meta"].get("ghRunId") == run_id
            and d["meta"].get("ghRunAttempt") == attempt)]
    for dep in sorted(candidates, key=_created):
        if dep.get("state") in IN_PROGRESS and now - _created(dep) >= stuck_after:
            return {"verdict": "stuck", **_info(dep)}

    prev = max(tagged, key=_created)
    state = prev.get("state")
    if state == "READY":
        info = _info(prev)
        # How long it took to become READY says whether ITS run could have
        # seen it READY, i.e. whether the served data was compared that
        # morning. Past its polling it was a pending morning: READY now,
        # but never verified. Two such mornings in a row are `unverified`.
        ready = prev.get("ready")
        until = _poll_until(prev)
        if until is not None and isinstance(ready, (int, float)) \
                and not isinstance(ready, bool):
            late = ready / 1000.0 > until - unverified_slack
        else:
            after = info.get("ready_after_seconds")
            late = after is not None and after > unverified_after
        if late:
            return {"verdict": "unverified", **info}
        return {"verdict": "ok", **info}
    if state in ("ERROR", "CANCELED"):
        # Not unresolved, so a READY newer than it exists.
        return {"verdict": "ok", "superseded": True, **_info(prev)}
    if state in IN_PROGRESS:
        # Still in progress a day later means its run was pending too.
        return {"verdict": "unverified", **_info(prev)}
    return {"verdict": "unread", "why": f"its state reads {state!r}", **_info(prev)}


def settle(last_read, now, budget):
    """The current state to act on once polling has stopped.

    `last_read` is `(epoch, readyState)` of the last SUCCESSFUL read, or None.
    A terminal state is final. An in-progress state is only taken as the
    present if it is fresh — read within one interval plus one inspect timeout
    of now; an older BUILDING says nothing about what happened since, so it is
    `unknown`, exactly like never having read anything.
    """
    if last_read is None:
        return "unknown"
    read_at, state = last_read
    if state in TERMINAL:
        return state
    if now - read_at <= budget.poll_interval + budget.inspect_timeout:
        return "pending"
    return "unknown"


def decide(current, previous_verdict):
    """(deploy step exit, run_freshness, require_index_change). spec.md's table."""
    prev_bad = previous_verdict in ("failed", "stuck")
    if current == "READY":
        return 0, True, False
    if current == "ERROR":
        return 1, False, False
    if current == "CANCELED":
        # A canceled deployment never shipped this bundle, so a count match only
        # counts if the counts moved (judge), whatever became of the previous.
        return 0, True, True
    if current == "pending":
        # Green only when the previous deployment's fate is known to be fine:
        # with it unread, nothing bounds a streak of late failures.
        # `unverified` too: two pending mornings in a row means the served data
        # has not been compared for two runs — the #85 failure ("200, correct
        # tools, old data") would go unseen for as long as the queue stays slow.
        return (1 if prev_bad or previous_verdict in ("unread", "unverified")
                else 0), False, False
    if current == "unknown":
        return 0, True, True
    if current == "unreadable":
        # Not one read of the deployment's state succeeded: the CLI or its
        # configuration cannot answer at all. Left to the served data, that
        # would be a green warning on every morning the counts moved, i.e. the
        # previous-deployment check of #94 switched off quietly.
        return 1, False, False
    # No deployment id could be established.
    return 1, False, False


def judge(freshness_rc, pre, committed):
    """The verdict when the deployment's own state did not settle it.

    `pre` is the snapshot taken before deploying (`{"status": "ok", "index":
    {...}}` or `{"status": "unanswered", ...}`), `committed` the committed index.
    Returns (exit code, message).
    """
    if freshness_rc != 0:
        # The check has already said what it saw. What it cannot know is that
        # this deployment's own state was never read: it may simply not have
        # landed yet, which is a different thing from a server gone stale.
        return 1, ("::error::This deployment's readyState was not established "
                   "(or it was CANCELED), so the disagreement above may mean it "
                   "has not landed (yet) rather than that a landed deploy is "
                   "stale; nothing here establishes which.")
    if pre.get("status") == "ok" and pre.get("index") != committed:
        return 0, ("::warning::The MCP server now serves the committed per-date "
                   "thread counts, which it did NOT serve before this deploy — "
                   "but this deployment was not seen READY (its state was not "
                   "read, or it was CANCELED), so which deployment is serving "
                   "them is unconfirmed.")
    if pre.get("status") == "ok":
        why = ("the server already served these same counts before this deploy")
    else:
        why = ("what the server served before this deploy could not be read")
    return 1, ("::error::The MCP server serves the committed per-date thread "
               f"counts, but {why}, so the match is not evidence that this "
               "deployment landed, and it was not seen READY either (its state "
               "was not read, or it was CANCELED). What is deployed is "
               "UNCONFIRMED.")


# --------------------------------------------------------------------------
# The parts that touch the outside world
# --------------------------------------------------------------------------

def _cli(cli, args, timeout):
    """(returncode, stdout, stderr). returncode None when the CLI could not be
    started or was stopped at `timeout`. argv is never printed: it would be the
    place a token ends up if one were ever added to it."""
    if timeout <= 0:
        return None, "", "no time left"
    try:
        proc = subprocess.run([cli, *args], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, "", f"stopped after {timeout:.0f}s"
    except OSError as exc:
        return None, "", f"could not start the CLI: {exc.strerror or exc}"
    return proc.returncode, proc.stdout, proc.stderr


def _poll_until(dep):
    raw = (dep.get("meta") or {}).get(POLL_UNTIL_KEY)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _required_deploy_argv_problem(deploy_argv):
    """Why the deploy argv is not the one this helper's guarantees rest on."""
    if "--token" in deploy_argv or any(a.startswith("--token=") for a in deploy_argv):
        return "the token must come from the environment, not the argv"
    if deploy_argv[:2] != ["deploy", "--prod"]:
        return "it must start with `deploy --prod`"
    for flag in ("--no-wait", "--json"):
        if flag not in deploy_argv:
            return f"it lacks {flag}"
    # The deploy keeps resolving its project from VERCEL_ORG_ID /
    # VERCEL_PROJECT_ID as it always has (and so does `list`); --scope makes the CLI look the team up
    # first, and a failure there would mean nothing is deployed at all.
    if "--scope" in deploy_argv or any(a.startswith("--scope=") for a in deploy_argv):
        return "the deploy must not carry --scope (only inspect does)"
    metas = [deploy_argv[i + 1] for i, a in enumerate(deploy_argv[:-1])
             if a in ("--meta", "-m")]
    keys = {m.split("=", 1)[0] for m in metas if "=" in m}
    if f"{META_KEY}={META_VALUE}" not in metas or not {"ghRunId", "ghRunAttempt"} <= keys:
        return "it lacks the ogDeploy / ghRunId / ghRunAttempt metadata"
    if POLL_UNTIL_KEY in keys:
        return f"{POLL_UNTIL_KEY} is the helper's to set, not the caller's"
    return None


def _meta_value(deploy_argv, key):
    for i, a in enumerate(deploy_argv[:-1]):
        if a in ("--meta", "-m") and deploy_argv[i + 1].startswith(key + "="):
            return deploy_argv[i + 1].split("=", 1)[1]
    return None


def _write_outputs(values):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def _snapshot(url, path, timeout):
    """What the server served BEFORE this deploy. Never fatal: the deploy goes
    ahead either way, and `judge` reads an unanswered snapshot as no evidence."""
    try:
        index = freshness.served_index(url, timeout=timeout)
        record = {"status": "ok", "index": index}
    except freshness.Unanswered as exc:
        record = {"status": "unanswered", "reason": str(exc)}
    write_json_atomic(path, record)
    return record


def _previous_line(prev):
    v = prev["verdict"]
    if v == "failed":
        return (f"earlier deployment {prev.get('id')} (run {prev.get('run')}, "
                f"created {prev.get('created')}) is in state {prev.get('state')}, "
                f"and the production list holds no READY deployment newer than it.")
    if v == "stuck":
        return (f"previous deployment {prev.get('id')} (run {prev.get('run')}) "
                f"was last listed as {prev.get('state')}, created "
                f"{prev.get('created')}: no final state seen for 20 hours or more.")
    return None


LIST_ATTEMPTS = 3
# Consecutive failed reads, with none ever succeeding, after which polling
# stops early: the CLI or its configuration cannot answer, and waiting out the
# whole budget would only delay saying so.
GIVE_UP_AFTER_FAILED_READS = 3

SCOPE_GUIDANCE = (
    "The token must belong to an account with access to the team that owns "
    "open-gikai-mcp (VERCEL_ORG_ID in the workflow); `inspect` is told that "
    "team with --scope.")


def _first_line(text):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:300]
    return ""


def _list(args, extra, budget, hard_deadline, clock, sleep):
    """`vercel list` for production, retried: one failed read would otherwise
    turn into `unread`, and that alone reds a pending morning. No --scope: the
    list resolves the project (and its team) from VERCEL_ORG_ID /
    VERCEL_PROJECT_ID like the deploy does; --scope would add a team lookup
    that can fail on its own."""
    for attempt in range(LIST_ATTEMPTS):
        timeout = min(budget.list_timeout, hard_deadline - clock())
        rc, out, _ = _cli(args.cli, ["list", "--environment", "production",
                                     "--json", *extra], timeout)
        if rc == 0 and _list_entries(out) is not None:
            return out
        if attempt + 1 < LIST_ATTEMPTS and hard_deadline - clock() > budget.poll_interval:
            sleep(budget.poll_interval)
    return None


def cmd_run(args, clock=time.time, sleep=time.sleep):
    deploy_argv = args.deploy_argv
    if deploy_argv and deploy_argv[0] == "--":
        deploy_argv = deploy_argv[1:]
    problem = _required_deploy_argv_problem(deploy_argv)
    if problem:
        print(f"::error::mcp_deploy_status.py was called with a deploy command "
              f"it cannot vouch for ({problem}). This is a defect in the "
              f"workflow, not a statement about Vercel; nothing was deployed.")
        return EXIT_USAGE
    run_id = _meta_value(deploy_argv, "ghRunId")
    attempt = _meta_value(deploy_argv, "ghRunAttempt")
    budget = Budget()
    epoch_env = os.environ.get("MCP_JOB_STARTED_EPOCH")
    job_started = float(epoch_env) if epoch_env else None
    started = clock()
    # Nothing in this helper may run past the job's own deadline, not only the
    # polling: a call cut short here is a read failure we can report, a job
    # cut short by GitHub is a `cancelled` nobody is told about.
    hard_deadline = started + budget.step_deadline
    if job_started is not None:
        hard_deadline = min(hard_deadline, job_started + budget.job_deadline)

    pre = _snapshot(args.url, args.pre_index,
                    max(1.0, min(budget.snapshot_timeout, hard_deadline - clock())))
    print(f"Before deploying, the MCP server answered: {pre['status']}")

    tagged = ["-m", f"{META_KEY}={META_VALUE}", "--limit", str(LIST_LIMIT)]
    out = _list(args, tagged, budget, hard_deadline, clock, sleep)
    running = (_list(args, ["--status", IN_PROGRESS_STATUS, *tagged], budget,
                     hard_deadline, clock, sleep) if out is not None else None)
    previous = classify_previous(out, run_id, attempt, clock(), budget.stuck_after,
                                 unverified_after=budget.poll_budget,
                                 # "" (unreadable), never None (= not
                                 # asked): a failed read must not fall back.
                                 in_progress_json=running if running is not None else "",
                                 unverified_slack=budget.poll_interval
                                 + budget.inspect_timeout)
    print(f"Previous tagged deployment: {previous['verdict']}")

    # When polling stops is decided now and recorded on the deployment, so the
    # next run can tell whether this one saw it READY (`unverified`). The
    # create's own time comes out of the polling, not on top of it.
    poll_deadline = min(budget.deadline(clock(), job_started), hard_deadline)
    deploy_argv = [*deploy_argv, "--meta",
                   f"{POLL_UNTIL_KEY}={int(poll_deadline)}"]
    rc, out, err = _cli(args.cli, deploy_argv,
                        min(budget.create_timeout, hard_deadline - clock()))
    if err:
        sys.stderr.write(err if err.endswith("\n") else err + "\n")
    created = parse_deployment(out)
    if created is None:
        out_l = _list(args, ["-m", f"ghRunId={run_id}",
                             "-m", f"ghRunAttempt={attempt}"],
                      budget, hard_deadline, clock, sleep)
        own = find_own(out_l, run_id, attempt)
        if own is not None and len(own) == 1:
            created = {"id": own[0], "url": None, "inspectorUrl": None}
            print(f"deploy printed no deployment id; this run's deployment was "
                  f"found in the list: {own[0]}")
        else:
            if own is None:
                seen = "and the deployment list could not be read either"
            elif not own:
                seen = ("and no deployment tagged with this run id and attempt "
                        "is in the list")
            else:
                seen = (f"and the list holds {len(own)} deployments tagged with "
                        f"this run id and attempt, so which one is this run's "
                        f"is ambiguous")
            msg = (f"::error::vercel deploy printed no deployment id, {seen}. "
                   f"Whether a deployment was created is UNCONFIRMED (this is "
                   f"not evidence that none was), and what the MCP server "
                   f"serves has not been compared.")
            line = _previous_line(previous)
            if line:
                msg += " Also: " + line
            print(msg)
            if "Project not found" in (err or ""):
                print("::error::The CLI said 'Project not found'. Do not take that "
                      "literally: VERCEL_PROJECT_ID/VERCEL_ORG_ID in the workflow "
                      "are set from apps/mcp/.vercel/project.json, so check (a) that "
                      "the VERCEL_TOKEN secret belongs to an account with access to "
                      "the TEAM that owns open-gikai-mcp — a personal-scope token "
                      "cannot see a team project and reports it as missing — and "
                      "(b) that the ids still name a live project, read off the "
                      "Vercel dashboard, not off the gitignored "
                      "apps/mcp/.vercel/project.json.")
            _write_outputs({"state": "unconfirmed", "deployment_id": "",
                            "run_freshness": "false",
                            "require_index_change": "false"})
            _write_decision(args.decision, "unconfirmed", None, previous)
            return 1

    dep_id = created["id"]
    where = f" ({created['inspectorUrl']})" if created.get("inspectorUrl") else ""
    print(f"Deployment {dep_id}{where} created; asking for its readyState.")

    poll_start = clock()
    deadline = min(int(poll_deadline), hard_deadline)
    last_read = None
    failed_in_a_row = 0
    first_error = ""
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        rc, out, err = _cli(args.cli, ["inspect", dep_id, "--json",
                                       "--scope", args.scope],
                            min(budget.inspect_timeout, remaining))
        state = parse_ready_state(out)
        if state is not None:
            last_read = (clock(), state)
            failed_in_a_row = 0
            if state in TERMINAL:
                break
        else:
            failed_in_a_row += 1
            first_error = first_error or _first_line(err) or _first_line(out)
            if last_read is None and failed_in_a_row >= GIVE_UP_AFTER_FAILED_READS:
                break
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(budget.poll_interval, remaining))
    # One slow call at the very end must not turn a build we just saw running
    # into `unknown` (and so, through the served data, into the false red #94
    # removes): if the last successful read is in progress but stale, read
    # again, up to twice, within what the job's own deadline still allows.
    for _ in range(2):
        if (last_read is None or last_read[1] in TERMINAL
                or settle(last_read, clock(), budget) != "unknown"):
            break
        remaining = hard_deadline - clock()
        if remaining <= 1:
            break
        rc, out, err = _cli(args.cli, ["inspect", dep_id, "--json",
                                       "--scope", args.scope],
                            min(budget.inspect_timeout, remaining))
        state = parse_ready_state(out)
        if state is not None:
            last_read = (clock(), state)
    now = clock()
    current = "unreadable" if last_read is None else settle(last_read, now, budget)
    print(f"deploy_wait_seconds={now - poll_start:.0f} "
          f"last_readyState={last_read[1] if last_read else 'none'}")

    code, run_freshness, require_change = decide(current, previous["verdict"])
    _write_outputs({"state": current.lower(), "deployment_id": dep_id,
                    "run_freshness": str(run_freshness).lower(),
                    "require_index_change": str(require_change).lower()})
    _write_decision(args.decision, current, dep_id, previous)

    last = (f"the last successful read, at {_iso(last_read[0])}, was "
            f"{last_read[1]}" if last_read else "no read of its state succeeded")
    prev_line = _previous_line(previous)
    if current == "READY":
        print(f"Deployment {dep_id} is READY; the freshness check decides.")
    elif current == "ERROR":
        print(f"::error::deployment {dep_id}{where} has readyState ERROR.")
    elif current == "CANCELED":
        print(f"::warning::deployment {dep_id}{where} has readyState CANCELED; "
              f"the served data decides below.")
    elif current == "pending":
        msg = (f"deployment {dep_id}{where}: when this job stopped waiting, "
               f"{last}. Whether production was updated is UNCONFIRMED, and it "
               f"may still end ERROR or CANCELED; the next run of this job reads "
               f"this deployment's final state.")
        if prev_line:
            print(f"::error::{msg} And {prev_line}")
        elif previous["verdict"] == "unverified":
            print(f"::error::{msg} And the previous tagged deployment "
                  f"{previous.get('id')} (run {previous.get('run')}) became "
                  f"READY only after, or within one poll of the end of, its own "
                  f"run's polling — so that run may not have seen it READY, and "
                  f"the served data may not have been compared with the committed "
                  f"data on two runs in a row (its log says whether it was: look "
                  f"for its Verify step). This red says the check may not be "
                  f"happening, not that "
                  f"the server is stale: python3 scripts/check_mcp_freshness.py "
                  f"--attempts 1 answers that.")
        elif previous["verdict"] == "unread":
            print(f"::error::{msg} And the previous tagged deployment's state "
                  f"could not be read ({previous.get('why')}), so nothing bounds "
                  f"how long deploys like this one can go unverified.")
        else:
            print(f"::warning::{msg}")
    elif current == "unreadable":
        detail = f" The CLI's first error: {first_error}" if first_error else ""
        print(f"::error::deployment {dep_id}{where} was created, but not one "
              f"read of its readyState succeeded ({failed_in_a_row} in a row "
              f"failed), so whether it landed is UNCONFIRMED and the previous "
              f"deployment's fate cannot be followed up either.{detail} "
              f"{SCOPE_GUIDANCE}")
    else:  # unknown
        print(f"::warning::deployment {dep_id}{where}: its current readyState "
              f"could not be established ({last}). The served data decides "
              f"below.")
    if previous["verdict"] == "unread" and current != "pending":
        print(f"::warning::the previous tagged deployment's state could not be "
              f"read ({previous.get('why')}); nothing here says it succeeded.")
    elif prev_line and current not in ("pending", "READY"):
        print(f"::warning::{prev_line}")
    return code


def _write_decision(path, current, dep_id, previous):
    if not path:
        return
    write_json_atomic(path, {"state": current, "deployment_id": dep_id,
                             "previous": previous})


def cmd_judge(args):
    try:
        with open(args.pre_index, encoding="utf-8") as fh:
            pre = json.load(fh)
        if not isinstance(pre, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        pre = {"status": "unanswered", "reason": f"snapshot unreadable: {exc}"}
    try:
        committed = freshness.committed_index(args.threads_dir)
    except freshness.Unanswered as exc:
        print(f"::error::{exc}")
        return 1
    code, msg = judge(args.freshness_rc, pre, committed)
    if msg:
        print(msg)
    if code != 0 and args.decision:
        try:
            with open(args.decision, encoding="utf-8") as fh:
                previous = json.load(fh).get("previous") or {}
        except (OSError, ValueError, AttributeError):
            previous = {}
        line = _previous_line(previous) if previous.get("verdict") else None
        if line:
            print(f"::error::Also: {line}")
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run")
    run.add_argument("--cli", required=True)
    run.add_argument("--scope", required=True)
    run.add_argument("--pre-index", required=True)
    run.add_argument("--decision", required=True)
    run.add_argument("--url", default=freshness.DEFAULT_URL)
    run.add_argument("deploy_argv", nargs=argparse.REMAINDER)

    jd = sub.add_parser("judge")
    jd.add_argument("--freshness-rc", type=int, required=True)
    jd.add_argument("--pre-index", required=True)
    jd.add_argument("--threads-dir", required=True)
    jd.add_argument("--decision", required=True)

    args = parser.parse_args(argv)
    if args.command == "run":
        if not args.scope:
            print("::error::mcp_deploy_status.py run needs a non-empty --scope "
                  "(VERCEL_ORG_ID); nothing was deployed.")
            return EXIT_USAGE
        return cmd_run(args)
    return cmd_judge(args)


if __name__ == "__main__":
    sys.exit(main())
