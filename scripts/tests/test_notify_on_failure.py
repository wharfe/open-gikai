"""Contract tests for the failure notifiers in daily-batch.yml (#90).

Before #90 one job, `notify-on-failure`, needed the publish AND deploy-mcp AND
verify-site, so a publish that died two minutes in raised its issue only after
the other two finished — ~19 minutes on the normal path, up to ~46-60 when one
of them was slow. The fix splits the notifier in two, and these tests pin the
three things the split must not lose:

1. a publish failure is reported without waiting for deploy-mcp / verify-site;
2. deploy-mcp and verify-site failures are still reported (#85, #102), and a
   publish failure is not reported a second time by the downstream notifier;
3. one morning cannot open two `pipeline-failure` issues: every job that can
   create one runs in a single total order (stuck -> publish -> downstream), so
   each later one finds the issue the earlier one opened.

The workflow is read with pyyaml and the `if:` expressions are EVALUATED over a
table of job results rather than substring-matched, because the failure modes
here are operator precedence and `failure()`'s ancestor semantics, which a
substring test cannot see.
"""

import itertools
import os
import re
import stat
import subprocess

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")

PUBLISH = "fetch-and-summarize"
STUCK = "notify-stuck-batch"
NOTIFY_PUBLISH = "notify-on-failure"
NOTIFY_DOWNSTREAM = "notify-downstream-failure"
DOWNSTREAM = ("deploy-mcp", "verify-site")
LABEL = "pipeline-failure"
SHARED_MARKER = "# --- shared create-or-update"


def _jobs():
    yaml = pytest.importorskip("yaml")
    with open(WORKFLOW, encoding="utf-8") as f:
        return yaml.safe_load(f)["jobs"]


def _needs(job):
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _ancestors(jobs, name):
    seen, stack = set(), list(_needs(jobs[name]))
    while stack:
        n = stack.pop()
        if n not in seen:
            seen.add(n)
            stack.extend(_needs(jobs[n]))
    return seen


def _run_script(job):
    runs = [s["run"] for s in job.get("steps", []) if "run" in s]
    assert len(runs) == 1, "a notifier is expected to be one shell step"
    return runs[0]


# --- a small evaluator for the `if:` expressions this workflow uses ---------

_STATUS_FNS = ("success()", "failure()", "always()", "cancelled()")


def _evaluate_if(expr, jobs, name, results, run_cancelled):
    """Evaluate a job-level `if:` the way GitHub does for the subset used here:
    status functions over ALL ancestors, `needs.<id>.result`, `!`, `&&`, `||`,
    `==`, parentheses, and the implicit `success() &&` when no status function
    appears."""
    expr = (expr or "").strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    if not any(fn in expr for fn in _STATUS_FNS):
        expr = "success() && (" + (expr or "true") + ")"
    anc = [results[a] for a in _ancestors(jobs, name)]
    env = {
        "_success": not run_cancelled and all(r == "success" for r in anc),
        "_failure": not run_cancelled and any(r == "failure" for r in anc),
        "_always": True,
        "_cancelled": run_cancelled,
    }

    def need(m):
        job_id = m.group(1)
        assert job_id in _needs(jobs[name]), (
            f"{name} reads needs.{job_id} without needing it")
        return repr(results[job_id])

    py = re.sub(r"needs\.([\w-]+)\.result", need, expr)
    for fn in ("success", "failure", "always", "cancelled"):
        py = py.replace(fn + "()", "_" + fn)
    py = py.replace("&&", " and ").replace("||", " or ")
    py = re.sub(r"!(?!=)", " not ", py)
    py = py.replace("true", "True").replace("false", "False")
    return bool(eval(py, {"__builtins__": {}}, env))  # noqa: S307 - test-only, fixed vocabulary


def _simulate(jobs, publish, stuck, deploy, verify, run_cancelled=False,
              publish_notifier_breaks=None):
    """Which notifiers run, given the results of the jobs they depend on."""
    results = {PUBLISH: publish, STUCK: stuck,
               "deploy-mcp": deploy, "verify-site": verify}
    fired = {}
    for name in (NOTIFY_PUBLISH, NOTIFY_DOWNSTREAM):  # topological order
        fired[name] = _evaluate_if(jobs[name].get("if"), jobs, name,
                                   results, run_cancelled)
        if not fired[name]:
            results[name] = "skipped"
        elif name == NOTIFY_PUBLISH and publish_notifier_breaks:
            results[name] = publish_notifier_breaks  # "failure" or "cancelled"
        else:
            results[name] = "success"
    return fired


RESULTS = ("success", "failure", "skipped", "cancelled")


# --- 1. the publish is reported without waiting ------------------------------

def test_the_publish_notifier_does_not_wait_for_deploy_or_verify():
    """The whole of #90: `needs` waits for every listed job, so any of the two
    slow downstream jobs in it delays the publish-failure issue by its runtime."""
    jobs = _jobs()
    anc = _ancestors(jobs, NOTIFY_PUBLISH)
    assert PUBLISH in anc
    for slow in DOWNSTREAM:
        assert slow not in anc, (
            f"{NOTIFY_PUBLISH} waits for {slow}; a publish that fails at minute 2 "
            f"would raise its issue only after {slow} finishes (#90)")
    # test_systemic_failure.py pins this too; restated here because it is half
    # of why the publish side is exact: its only failing ancestors are the
    # publish and the stuck notifier.
    assert jobs[NOTIFY_PUBLISH]["if"] == "failure()"


def test_a_publish_failure_is_reported_exactly_once():
    jobs = _jobs()
    for deploy, verify in itertools.product(("success", "skipped"), repeat=2):
        fired = _simulate(jobs, "failure", "success", deploy, verify)
        assert fired == {NOTIFY_PUBLISH: True, NOTIFY_DOWNSTREAM: False}, (
            deploy, verify, fired)


# --- 2. downstream failures still notify, without re-reporting the publish ---

@pytest.mark.parametrize("deploy,verify", [
    ("failure", "success"), ("success", "failure"), ("failure", "failure"),
    ("failure", "skipped"), ("skipped", "failure"),
])
@pytest.mark.parametrize("publish", ["success", "failure"])
def test_a_downstream_failure_is_reported(publish, deploy, verify):
    """#85 (stale MCP server) and #102 (stale site) both looked like nothing
    but a red check. The downstream notifier must fire whatever the publish
    did, and whether or not the publish notifier ran."""
    fired = _simulate(_jobs(), publish, "success", deploy, verify)
    assert fired[NOTIFY_DOWNSTREAM], (publish, deploy, verify)


def test_the_downstream_notifier_fires_only_for_its_own_jobs():
    """`failure()` would see the publish as an ancestor and re-report it, so
    the condition must read the two results explicitly. Evaluated over every
    combination rather than string-matched, so a dropped parenthesis or a
    bare failure() is caught."""
    jobs = _jobs()
    for publish, stuck, deploy, verify, breaks in itertools.product(
            RESULTS, RESULTS, RESULTS, RESULTS, (None, "failure", "cancelled")):
        fired = _simulate(jobs, publish, stuck, deploy, verify,
                          publish_notifier_breaks=breaks)
        # The extra cases: a notifier before it broke. The publish notifier
        # ran and failed or timed out (nothing else would say the publish
        # failure went unreported), or the stuck notifier timed out (its
        # failure is already the publish notifier's failure()).
        expected = ("failure" in (deploy, verify)
                    or bool(breaks and fired[NOTIFY_PUBLISH])
                    or stuck == "cancelled")
        assert fired[NOTIFY_DOWNSTREAM] == expected, (
            publish, stuck, deploy, verify, breaks, fired)


def test_nothing_is_reported_for_a_cancelled_run():
    jobs = _jobs()
    for combo in itertools.product(RESULTS, repeat=4):
        fired = _simulate(jobs, *combo, run_cancelled=True)
        assert not any(fired.values()), (combo, fired)


def test_the_two_notifier_bodies_name_their_own_jobs():
    jobs = _jobs()
    publish_body = _run_script(jobs[NOTIFY_PUBLISH]).split(SHARED_MARKER)[0]
    downstream_body = _run_script(jobs[NOTIFY_DOWNSTREAM]).split(SHARED_MARKER)[0]
    assert "**fetch-and-summarize**" in publish_body
    for job in DOWNSTREAM:
        assert f"**{job}**" in downstream_body
        assert f"**{job}**" not in publish_body
    assert "**fetch-and-summarize**" not in downstream_body


# --- 3. one morning, one issue ----------------------------------------------

def test_every_issue_creator_runs_in_one_total_order():
    """Three jobs can open a `pipeline-failure` issue. If any two of them can
    run at the same time, both can see "no open issue" and both create one.
    Before #90 the publish notifier was kept apart from the stuck notifier only
    by waiting out deploy-mcp; once it stops waiting, only `needs` keeps them
    apart."""
    jobs = _jobs()
    creators = [n for n, j in jobs.items()
                if any("gh issue create" in str(s.get("run", ""))
                       for s in j.get("steps", []))]
    assert sorted(creators) == sorted([STUCK, NOTIFY_PUBLISH, NOTIFY_DOWNSTREAM]), (
        f"a new job creates issues ({creators}); put it in the order below")
    assert STUCK in _ancestors(jobs, NOTIFY_PUBLISH)
    assert NOTIFY_PUBLISH in _ancestors(jobs, NOTIFY_DOWNSTREAM)


def test_the_create_or_update_logic_is_the_same_in_both_notifiers():
    """Inlined in both jobs rather than shared through a reusable workflow on
    purpose: a mistake in a called workflow fails the whole run at startup,
    publish included, and pytest cannot see it. The cost of inlining is drift,
    and this is what stops it — the dedup key and the create-or-comment logic
    must be byte-identical."""
    jobs = _jobs()
    tails = []
    for name in (NOTIFY_PUBLISH, NOTIFY_DOWNSTREAM):
        script = _run_script(jobs[name])
        assert script.count(SHARED_MARKER) == 1, name
        tails.append(script[script.index(SHARED_MARKER):])
    assert tails[0] == tails[1]
    assert f"--label {LABEL}" in tails[0]
    # /issues also returns pull requests and stops at one page: without
    # --paginate an open issue on page 2 reads as "none", with no warning.
    assert "gh api --paginate" in tails[0]


@pytest.mark.parametrize("name", [NOTIFY_PUBLISH, NOTIFY_DOWNSTREAM])
def test_each_notifier_can_write_issues(name):
    job = _jobs()[name]
    assert job.get("permissions", {}).get("issues") == "write"
    assert "${{" not in _run_script(job), (
        "expressions go through env, not into the shell text")


def test_nothing_in_the_notifier_chain_can_hang_for_hours():
    """Each job in the chain holds every later one (and, through the
    workflow-level concurrency group, the next morning). The default timeout is
    360 minutes, which would make a publish failure LATER than before #90."""
    jobs = _jobs()
    slow = {PUBLISH, *DOWNSTREAM}  # their own budgets are pinned elsewhere
    chain = (_ancestors(jobs, NOTIFY_DOWNSTREAM) | {NOTIFY_DOWNSTREAM}) - slow
    assert {STUCK, NOTIFY_PUBLISH} <= chain
    for name in chain:
        assert 0 < int(jobs[name].get("timeout-minutes", 0)) <= 10, name


def _step_env(job):
    return next(s for s in job["steps"] if "run" in s).get("env", {})


def test_both_notifiers_give_gh_the_same_environment():
    """No checkout, so gh cannot infer the repo: drop GH_REPO from one job and
    every gh call there fails, and its notification becomes a red check nobody
    opens. The shell is pinned identical above; the env it runs in is too."""
    jobs = _jobs()
    envs = [_step_env(jobs[n]) for n in (NOTIFY_PUBLISH, NOTIFY_DOWNSTREAM)]
    for key in ("GH_TOKEN", "GH_REPO", "RUN_URL"):
        assert key in envs[0] and envs[0][key] == envs[1].get(key), key


def _fake_gh(tmp_path):
    state = tmp_path / "gh-state"
    state.mkdir()
    gh = tmp_path / "bin" / "gh"
    gh.parent.mkdir()
    gh.write_text(f"""#!/bin/bash
S={state}
[ -n "$GH_REPO" ] || {{ echo "fatal: not a git repository" >&2; exit 1; }}
echo "$*" >> "$S/calls"
case "$1 $2" in
  "label create") exit 0 ;;
  "issue list") echo "search-backed lookup used" >&2; exit 1 ;;
  "api --paginate")
    case "$3" in "repos/$GH_REPO/issues?"*"labels=pipeline-failure"*"state=open"*) ;;
      *) echo "unexpected api call: $3" >&2; exit 1 ;; esac
    if [ -f "$S/list-fails" ]; then n=$(cat "$S/list-fails")
      if [ "$n" -gt 0 ]; then echo $((n-1)) > "$S/list-fails"; exit 1; fi
    fi
    [ -f "$S/issue" ] && cat "$S/issue"; exit 0 ;;
  "issue create") echo 1 > "$S/issue"; echo create >> "$S/log" ;;
  "issue comment") echo "comment $3" >> "$S/log" ;;
esac
""")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    return gh.parent, state


_EXPR_VALUES = {
    "github.repository": "owner/repo",
    "needs.notify-stuck-batch.result": "success",
    "needs.deploy-mcp.result": "failure",
    "needs.verify-site.result": "success",
    "needs.notify-on-failure.result": "success",
}


def _run_notifier(job, bindir):
    """Run a notifier's shell the way Actions does, in the env its YAML gives
    it (expressions replaced by stand-ins), so a key missing from the job's
    env is missing here too."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GH_")}
    env.update(PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
               LOOKUP_RETRY_SLEEP="0")
    for key, value in _step_env(job).items():
        env[key] = re.sub(r"\$\{\{\s*([^}]+?)\s*\}\}",
                          lambda m: _EXPR_VALUES.get(m.group(1), "x"), str(value))
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _run_script(job)],
        env=env, check=True, capture_output=True, text=True)


def test_a_morning_with_both_failures_opens_one_issue(tmp_path):
    """Run both notifier scripts, in the order `needs` imposes, against a gh
    that remembers what it created: the second one must comment on the first
    one's issue, not open its own."""
    jobs = _jobs()
    bindir, state = _fake_gh(tmp_path)
    for name in (NOTIFY_PUBLISH, NOTIFY_DOWNSTREAM):
        _run_notifier(jobs[name], bindir)
    assert (state / "log").read_text().split("\n")[:2] == ["create", "comment 1"]
    calls = (state / "calls").read_text()
    assert calls.count("issue create") == 1
    assert "deploy-mcp: failure" in calls


def test_a_failed_lookup_is_retried_and_not_read_as_no_issue(tmp_path):
    """`|| true` on the lookup used to turn an API blip into "no open issue",
    i.e. a second issue on the morning the API is flaky. (The fake gh also
    refuses `gh issue list`: that is search-backed and can miss the issue the
    previous job created seconds earlier.)"""
    jobs = _jobs()
    bindir, state = _fake_gh(tmp_path)
    _run_notifier(jobs[NOTIFY_PUBLISH], bindir)
    (state / "list-fails").write_text("2")
    _run_notifier(jobs[NOTIFY_DOWNSTREAM], bindir)
    assert (state / "log").read_text().split("\n")[:2] == ["create", "comment 1"]


def test_a_lookup_that_never_answers_still_notifies_and_says_so(tmp_path):
    """Losing the notification is worse than a possible duplicate."""
    bindir, state = _fake_gh(tmp_path)
    (state / "list-fails").write_text("3")
    out = _run_notifier(_jobs()[NOTIFY_PUBLISH], bindir)
    assert (state / "log").read_text().split("\n")[0] == "create"
    assert "::warning::" in out.stdout
    assert "check for a duplicate" in (state / "calls").read_text()
