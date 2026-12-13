"""#88: deploy-mcp deploys the commit the publish pushed, not the branch tip.

The job used to check out `github.ref_name`, the tip of main at the moment it
started. A push landing between the publish's push and that checkout went to
production without this run having published it, and the freshness check agreed
with itself, because it compares the server with the same checkout.

Now the commit step writes the pushed SHA, the job exports it, and deploy-mcp
both starts on it and checks it out. A mistake anywhere in that chain makes
deploy-mcp skip every morning, and a skipped job notifies nobody (#85), so the
chain is followed from what the step really writes, with real git, and the job's
`if:` is evaluated rather than searched for substrings.
"""

import os
import re
import subprocess

import pytest

from .test_notify_on_failure import _evaluate_if, _jobs
from .test_push_race import (GIT_ENV, _diverged_clone, _git, _push_tail,
                             _reject_pushes, _remote_tip, _set_main)

PUBLISH = "fetch-and-summarize"
OUTPUT = "published_sha"
SHA_REF = "needs.%s.outputs.%s" % (PUBLISH, OUTPUT)
DEFAULT_BRANCH = ("github.ref == format('refs/heads/{0}', "
                  "github.event.repository.default_branch)")


def _run_tail(repo, output_file):
    """Run the step's own shell; return (process, what it wrote as outputs).

    GITHUB_OUTPUT is always set or removed here, never inherited: a GitHub
    runner sets it for pytest too, and an inherited one would hide a tail that
    cannot run without it.
    """
    env = dict(os.environ, GITHUB_REF_NAME="main", **GIT_ENV)
    for name in ("GITHUB_OUTPUT", "RUN_START_OID"):
        env.pop(name, None)
    if output_file is not None:
        output_file.write_text("", encoding="utf-8")
        env["GITHUB_OUTPUT"] = str(output_file)
    proc = subprocess.run(["bash", "-e", "-c", _push_tail()], cwd=str(repo),
                          capture_output=True, text=True, timeout=120, env=env)
    if output_file is None:
        return proc, None
    lines = output_file.read_text(encoding="utf-8").splitlines()
    return proc, dict(line.split("=", 1) for line in lines)


def _head(repo):
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _synced(repo):
    """Take in the other push, so that a plain first push is accepted."""
    _git(repo, "pull", "-q", "--rebase", "origin", "main")


# --- the SHA the commit step writes ------------------------------------------


def test_deploy_mcp_sha_is_the_pushed_commit_on_a_plain_push(tmp_path):
    remote, ours = _diverged_clone(tmp_path)
    _synced(ours)
    before = _head(ours)
    proc, outputs = _run_tail(ours, tmp_path / "out")
    assert proc.returncode == 0, proc.stderr
    assert outputs == {OUTPUT: before}
    assert _remote_tip(remote) == before


def test_deploy_mcp_sha_is_the_rebased_commit_after_a_lost_race(tmp_path):
    """The rebase rewrites the commit, so a SHA taken before it never reaches
    the remote."""
    remote, ours = _diverged_clone(tmp_path)
    before = _head(ours)
    proc, outputs = _run_tail(ours, tmp_path / "out")
    assert proc.returncode == 0, proc.stderr
    assert outputs == {OUTPUT: _remote_tip(remote)}
    assert outputs[OUTPUT] == _head(ours) != before


def test_deploy_mcp_sha_is_not_a_push_that_landed_right_after_ours(tmp_path):
    """The race in #88 itself: reading the remote tip back would export the
    other commit."""
    remote, ours = _diverged_clone(tmp_path)
    _synced(ours)
    hook = remote / "hooks" / "post-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(
        "#!/bin/sh\n"
        "NEW=$(git commit-tree -p main -m later 'main^{tree}') || exit 1\n"
        "git update-ref refs/heads/main \"$NEW\"\n", encoding="utf-8")
    hook.chmod(0o755)
    proc, outputs = _run_tail(ours, tmp_path / "out")
    assert proc.returncode == 0, proc.stderr
    assert _remote_tip(remote) != _head(ours), "the later push never landed"
    assert outputs == {OUTPUT: _head(ours)}


def test_deploy_mcp_sha_is_absent_when_there_was_nothing_to_push(tmp_path):
    """Includes the morning whose only push was summarize.py's early sidecar
    one: the commit step then finds nothing ahead."""
    remote, ours = _diverged_clone(tmp_path)
    _git(ours, "reset", "-q", "--hard", "origin/main")
    tip = _remote_tip(remote)
    proc, outputs = _run_tail(ours, tmp_path / "out")
    assert proc.returncode == 0, proc.stderr
    assert outputs == {}
    assert _remote_tip(remote) == tip


def test_deploy_mcp_sha_is_absent_when_every_push_was_refused(tmp_path):
    remote, ours = _diverged_clone(tmp_path)
    _synced(ours)
    _reject_pushes(remote, 4)
    proc, outputs = _run_tail(ours, tmp_path / "out")
    assert proc.returncode != 0
    assert outputs == {}


def test_deploy_mcp_sha_is_absent_when_the_remote_was_rewound(tmp_path):
    remote, ours, base = _rewound(tmp_path)
    proc, outputs = _run_tail(ours, tmp_path / "out")
    assert proc.returncode != 0
    assert outputs == {}
    assert _remote_tip(remote) == base


def _rewound(tmp_path):
    remote, ours = _diverged_clone(tmp_path)
    _synced(ours)
    base = _git(ours, "rev-parse", "origin/main~1").stdout.strip()
    _set_main(remote, base)
    return remote, ours, base


def test_deploy_mcp_sha_does_not_cost_a_push_when_there_is_no_output_file(tmp_path):
    """The other tests of this step run it without GITHUB_OUTPUT."""
    remote, ours = _diverged_clone(tmp_path)
    proc, _ = _run_tail(ours, None)
    assert proc.returncode == 0, proc.stderr
    assert _remote_tip(remote) == _head(ours)


# --- from the step to the checkout -------------------------------------------


def test_deploy_mcp_checks_out_the_sha_the_commit_step_wrote(tmp_path):
    _, ours = _diverged_clone(tmp_path)
    _, outputs = _run_tail(ours, tmp_path / "out")
    (written,) = outputs
    jobs = _jobs()
    # _push_tail() reads the step whose id is `commit`.
    assert jobs[PUBLISH]["outputs"].get(OUTPUT) == (
        "${{ steps.commit.outputs.%s }}" % written)

    checkouts = [s for s in jobs["deploy-mcp"]["steps"]
                 if str(s.get("uses", "")).startswith("actions/checkout")]
    assert len(checkouts) == 1
    assert checkouts[0].get("with", {}).get("ref") == "${{ %s }}" % SHA_REF, (
        "deploy-mcp must check out the commit the publish pushed (#88)")


@pytest.mark.parametrize("publish, run_cancelled, default_branch, sha, starts", [
    ("success", False, True, "abc", True),
    # The publish reds on its last steps, after the push.
    ("failure", False, True, "abc", True),
    # A job killed by its own timeout concludes `cancelled`; the run does not.
    ("cancelled", False, True, "abc", True),
    # No SHA: nothing was pushed. Starting would check out an empty `ref`,
    # which actions/checkout reads as github.sha: yesterday's data.
    ("success", False, True, "", False),
    ("failure", False, True, "", False),
    ("cancelled", False, True, "", False),
    ("success", False, False, "abc", False),
    ("success", True, True, "abc", False),
])
def test_deploy_mcp_starts_only_on_a_pushed_sha(
        publish, run_cancelled, default_branch, sha, starts):
    jobs = _jobs()
    expr = jobs["deploy-mcp"]["if"]
    for part, value in ((SHA_REF, repr(sha)),
                        (DEFAULT_BRANCH, str(default_branch).lower())):
        assert expr.count(part) == 1, f"`{part}` is not in `{expr}` exactly once"
        expr = expr.replace(part, value)
    assert not re.search(r"github\.|needs\.|format\(", expr), (
        f"this test does not know how to evaluate `{expr}`")
    assert _evaluate_if(expr, jobs, "deploy-mcp", {PUBLISH: publish},
                        run_cancelled) is starts
