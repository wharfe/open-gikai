"""#82: the day's data commit must survive something else pushing during the run.

The commit step measured `AHEAD` against the `origin/<branch>` its checkout
fetched and then pushed once. That count stays true while the remote moves on,
so any other push during the run turned this into a non-fast-forward rejection —
and under the workflow's `bash -e` the step died with the commit still only
local, i.e. the run produced everything and published none of it. On 2026-08-23
a hand push during a recovery run cost 236 assembled threads exactly that way.

These run the step's OWN shell against a scratch repo with a real diverged
remote, sliced out of the YAML rather than copied. `git push` behaviour is the
thing being fixed, so asserting on the workflow text would pass on a step that
still cannot push — which is how the bug got there: the block's comment already
reasoned carefully about the early sidecar push losing this race, and left the
final push treating it as fatal.

Half of these exist because the FIRST version of the fix lost the day too, in
two subtler ways, so read them as a list of the shapes that look right and are
not: a retry loop that spends a rebase without pushing it; a failed autostash
re-apply left in the index, which then makes every later `git pull` refuse and
burns the rest of the budget; a `continue` that skips a push; git's own English
diagnostics used as a counter (they are translated under a non-C locale); and a
"does not say X" assertion, which approves every other wording of X. Each of
those has a test here that fails when it is reintroduced — verified by
reintroducing them one at a time, not by inspection.
"""

import os
import shutil
import subprocess

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Enough identity for the scratch repos; the real job configures this once at
# the top of the workflow.
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def _push_tail():
    """The step's shell from the `AHEAD` guard to the end.

    Sliced, not copied: a copy drifts, and a drifted copy of a push retry is a
    test that reports a retry nothing runs.
    """
    yaml = pytest.importorskip("yaml")
    path = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")
    with open(path, encoding="utf-8") as fh:
        spec = yaml.safe_load(fh.read())
    steps = spec["jobs"]["fetch-and-summarize"]["steps"]
    run = next(s for s in steps if s.get("id") == "commit")["run"]
    marker = "if ! AHEAD="
    assert marker in run, "the commit step no longer has the expected push guard"
    return run[run.index(marker):]


def _git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], check=check,
                          capture_output=True, text=True,
                          env=dict(os.environ, **GIT_ENV))


def _diverged_clone(tmp_path, their_file="theirs.json", their_body="[]"):
    """A working repo one commit ahead, whose remote is one DIFFERENT commit ahead.

    Mirrors the real shape: the run committed locally (its early sidecar push
    already landed, so `git push` is the only thing left) and someone else
    pushed meanwhile.
    """
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)],
                   check=True, env=dict(os.environ, **GIT_ENV))

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True,
                   env=dict(os.environ, **GIT_ENV))
    (seed / "data").mkdir()
    (seed / "data" / "base.json").write_text("[]", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "base")
    _git(seed, "push", "-q", "origin", "main")

    ours = tmp_path / "ours"
    subprocess.run(["git", "clone", "-q", str(remote), str(ours)], check=True,
                   env=dict(os.environ, **GIT_ENV))
    # Our unpushed "day's data commit".
    (ours / "data" / "2026-05-14.json").write_text('[{"id": "t_1"}]',
                                                   encoding="utf-8")
    _git(ours, "add", "-A")
    _git(ours, "commit", "-q", "-m", "chore(pipeline): data")

    # Their push, landing after our checkout fetched origin/main.
    (seed / their_file).write_text(their_body, encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "theirs")
    _git(seed, "push", "-q", "origin", "main")

    return remote, ours


def _run_push(repo, path_prefix=None):
    # The timeout is a fence, not a tuning knob: the loop's whole job is to be
    # BOUNDED, so a regression to `while true` against a remote that keeps
    # refusing must fail this suite rather than hang it.
    env = dict(os.environ, GITHUB_REF_NAME="main", **GIT_ENV)
    if path_prefix:
        env["PATH"] = "%s:%s" % (path_prefix, env["PATH"])
    return subprocess.run(
        ["bash", "-e", "-c", _push_tail()], cwd=str(repo),
        capture_output=True, text=True, timeout=120, env=env)


def _git_call_log(tmp_path):
    """Log every `git` the step under test runs, and return (log, PATH prefix).

    The bound is "how many times did it try to push", and nothing else measures
    that. A pre-receive hook counts only pushes that REACHED the remote, so it
    silently misses every client-side non-fast-forward rejection — which is the
    first attempt always, and all four when the fetch is broken. Counting git's
    own "failed to push some refs" instead just swaps that hole for a locale
    dependency. So intercept the invocation.
    """
    real = shutil.which("git")
    if real is None:
        pytest.skip("git is not installed")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "git-calls.log"
    shim = bindir / "git"
    shim.write_text(
        '#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\nexec "%s" "$@"\n' % (log, real),
        encoding="utf-8")
    shim.chmod(0o755)
    return log, str(bindir)


def _pushes(log):
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text(encoding="utf-8").splitlines()
               if line.startswith("push "))


def _reject_pushes(remote, times):
    """Make the remote refuse the first `times` pushes, and count every attempt.

    A synthetic refusal on purpose: the tests above already prove the loop
    survives a REAL diverged remote, and what these need to control is how many
    times in a row the push is refused — which is the loop's bound, not git's
    behaviour.
    """
    counter = remote / "push-attempts"
    hooks = remote / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        'N=$(cat "%s" 2>/dev/null || echo 0)\n'
        "N=$((N+1))\n"
        'echo "$N" > "%s"\n'
        'if [ "$N" -le %d ]; then\n'
        '  echo "simulated: someone else pushed first" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n" % (counter, counter, times),
        encoding="utf-8")
    hook.chmod(0o755)
    return counter


def _attempts(counter):
    return int(counter.read_text(encoding="utf-8").strip()) if counter.exists() else 0


def _remote_subjects(remote):
    out = subprocess.run(["git", "-C", str(remote), "log", "--format=%s", "main"],
                         check=True, capture_output=True, text=True,
                         env=dict(os.environ, **GIT_ENV)).stdout
    return out.split("\n")


def test_a_concurrent_push_no_longer_costs_the_day_its_commit(tmp_path):
    """The whole point. Both commits must end up on the remote."""
    remote, ours = _diverged_clone(tmp_path)
    proc = _run_push(ours)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    subjects = _remote_subjects(remote)
    assert "chore(pipeline): data" in subjects, (
        "the run's data commit never reached the remote: " + proc.stdout + proc.stderr)
    assert "theirs" in subjects, "the other push was discarded — this must rebase, not force"


def test_the_first_push_is_plain_and_says_nothing(tmp_path):
    """Attempt 0 must be a bare push, not a rebase-then-push.

    Every morning the remote has NOT moved is this path, so folding the first
    attempt into the retry shape would spend a fetch and announce "push
    rejected" on runs where nothing was ever rejected — an alarm that fires
    daily is an alarm that gets ignored, and this block's whole value is that
    its warnings mean something.
    """
    remote, ours = _diverged_clone(tmp_path)
    # Undo the divergence: the remote is exactly what our checkout fetched.
    _git(ours, "fetch", "-q", "origin")
    _git(ours, "reset", "-q", "--hard", "origin/main")
    (ours / "data" / "2026-05-14.json").write_text('[{"id": "t_1"}]',
                                                   encoding="utf-8")
    _git(ours, "add", "-A")
    _git(ours, "commit", "-q", "-m", "chore(pipeline): data")
    log, bindir = _git_call_log(tmp_path)

    proc = _run_push(ours, path_prefix=bindir)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "chore(pipeline): data" in _remote_subjects(remote)
    assert _pushes(log) == 1, "the uncontested push was not a single push"
    assert "::warning::" not in proc.stdout


def test_a_pre_existing_stash_is_not_reported_as_a_collision(tmp_path):
    """The collision test must key off THIS re-apply, not off any stash.

    `git stash list` is non-empty for reasons that have nothing to do with the
    rebase, and announcing that the autostash failed to re-apply then names a
    cause that did not happen — the same misreport as calling a fetch failure a
    conflict, one line further down.
    """
    remote, ours = _diverged_clone(tmp_path)
    (ours / "data" / "base.json").write_text("stashed away", encoding="utf-8")
    _git(ours, "stash", "-q")
    # A dirty tree the autostash CAN re-apply: the other push touched a
    # different file (`_diverged_clone`'s default).
    (ours / "data" / "base.json").write_text('[{"id": "hand-edited"}]',
                                             encoding="utf-8")

    proc = _run_push(ours)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "chore(pipeline): data" in _remote_subjects(remote)
    assert "left an unmerged index" not in proc.stdout, (
        "a pre-existing stash was reported as this rebase colliding")


def test_the_retry_is_a_rebase_and_not_a_merge(tmp_path):
    """A merge would publish the data too, so the assertion above passes either
    way. It has to be a rebase: the stalled-pipeline check in the same workflow
    draws its 10 runs out of `git log -n 40`, filtered to `^data: daily-batch
    run `. A merge commit is not miscounted by that grep — it eats one of the 40
    slots, which data commits already share with `chore(pipeline)` ones, so
    enough of them leave that check with fewer than 10 runs to judge a quiet
    streak on.
    """
    remote, ours = _diverged_clone(tmp_path)
    assert _run_push(ours).returncode == 0
    parents = subprocess.run(
        ["git", "-C", str(remote), "rev-list", "--merges", "--count", "main"],
        check=True, capture_output=True, text=True,
        env=dict(os.environ, **GIT_ENV)).stdout.strip()
    assert parents == "0", "the retry merged instead of rebasing"


def test_an_unstaged_tracked_file_does_not_block_the_rebase(tmp_path):
    """#75 leaves an unreadable data file deliberately unstaged, so the tree is
    dirty at push time by design. Without `--autostash` the rebase refuses to
    start and this fix would fail on exactly the mornings both features matter.
    """
    remote, ours = _diverged_clone(tmp_path)
    (ours / "data" / "base.json").write_text('[{"id": "hand-edited"}]',
                                             encoding="utf-8")
    proc = _run_push(ours)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "chore(pipeline): data" in _remote_subjects(remote)


def test_a_conflicting_push_fails_loudly_and_leaves_no_rebase_in_progress(tmp_path):
    """The other direction. A real conflict is a human decision, so retrying is
    wrong — but going quiet is worse: the commit dies with the runner, so the
    error has to say the data did not reach the site. And the rebase must be
    aborted, or the checkout is left mid-rebase for whatever runs next.
    """
    remote, ours = _diverged_clone(tmp_path, their_file="data/2026-05-14.json",
                                   their_body='[{"id": "conflict"}]')
    proc = _run_push(ours)
    assert proc.returncode != 0, "a conflict was swallowed: " + proc.stdout
    assert "::error::" in proc.stdout
    assert "LOCAL" in proc.stdout, (
        "the error does not say the commit never reached the site")
    assert not (ours / ".git" / "rebase-merge").exists()
    assert not (ours / ".git" / "rebase-apply").exists()


def test_nothing_to_push_stays_silent_and_green(tmp_path):
    """The no-op path. A retry loop that treats "already up to date" as a
    rejection would red every morning the pipeline finds nothing.
    """
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)],
                   check=True, env=dict(os.environ, **GIT_ENV))
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True,
                   env=dict(os.environ, **GIT_ENV))
    (seed / "base").write_text("x", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "base")
    _git(seed, "push", "-q", "origin", "main")
    ours = tmp_path / "ours"
    subprocess.run(["git", "clone", "-q", str(remote), str(ours)], check=True,
                   env=dict(os.environ, **GIT_ENV))

    proc = _run_push(ours)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Nothing to push" in proc.stdout
    assert "::warning::" not in proc.stdout


def test_the_last_rebase_the_loop_spends_is_actually_pushed(tmp_path):
    """The off-by-one that cost this fix its own point.

    The first version pushed first and rebased after, so the third rejection
    bought a rebase nothing ever pushed: the branch was left correctly replayed
    onto origin — one `git push` from published — and the step then exited 1 and
    threw it away. Three refusals is exactly the boundary, so this is the case
    that separates "3 pushes" from "3 rebase-and-retries".
    """
    # times=2, not 3: the very first push is refused client-side as a
    # non-fast-forward and never reaches the remote, so the hook only ever sees
    # the three post-rebase pushes. Refusing two of those makes the THIRD
    # rebase-and-retry the one that publishes — precisely the attempt the old
    # shape rebased for and then threw away.
    remote, ours = _diverged_clone(tmp_path)
    counter = _reject_pushes(remote, times=2)
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push(ours, path_prefix=bindir)
    assert proc.returncode == 0, (
        "the loop gave up holding a commit it had already rebased into a "
        "pushable state: " + proc.stdout + proc.stderr)
    assert "chore(pipeline): data" in _remote_subjects(remote)
    assert "(3/3)" in proc.stdout, "the third rebase-and-retry never ran"
    assert _attempts(counter) == 3
    assert _pushes(log) == 4


def test_a_permanently_rejecting_remote_stops_red_instead_of_looping(tmp_path):
    """The other side of the bound. A remote that never accepts must end the
    step, not spin until the job's timeout — and the error must not name a
    cause, because continuous pushes, branch protection and dead credentials
    all arrive here identically.
    """
    remote, ours = _diverged_clone(tmp_path)
    _reject_pushes(remote, times=99)
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push(ours, path_prefix=bindir)
    assert proc.returncode != 0
    assert _pushes(log) == 4, "the retry bound moved: " + proc.stdout
    assert ["(%d/3)" % n in proc.stdout for n in (1, 2, 3)] == [True] * 3
    assert "(4/3)" not in proc.stdout
    assert "::error::" in proc.stdout
    assert "LOCAL" in proc.stdout
    # The error must point at evidence rather than name a cause: continuous
    # pushes, branch protection and dead credentials all arrive here alike.
    assert "see the git output above" in proc.stdout


def test_a_fetch_failure_is_not_reported_as_a_conflict(tmp_path):
    """`git pull --rebase` fails for reasons that are not conflicts — a fetch
    that times out, expired credentials, a ref that will not resolve. None of
    those start a rebase, so `git rebase --abort` fails and `|| true` hides it,
    and announcing a conflict sends the operator hunting a hand edit nobody
    made. That is the morning-wasting misreport the exit-3 contract exists to
    avoid, one layer out.
    """
    remote, ours = _diverged_clone(tmp_path)
    _git(ours, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push(ours, path_prefix=bindir)
    assert proc.returncode != 0
    assert "stopped part-way" not in proc.stdout, (
        "a fetch failure was reported as the rebase having stopped on a conflict")
    # It is retryable, like a lost push: the bound decides when to stop, not
    # the first failure.
    assert proc.stdout.count("NO rebase was started") == 3
    # And every attempt still PUSHED. Counting the warnings alone would pass
    # against a `continue` re-introduced in this branch only — which is the
    # exact regression that turns three retries into none.
    assert _pushes(log) == 4, (
        "a failed fetch skipped the push it was supposed to keep attempting")


def test_an_unapplyable_autostash_still_publishes_the_day(tmp_path):
    """#75's deliberately-unstaged file colliding with the other push.

    `git pull --rebase --autostash` exits 0 here: git finishes the rebase, says
    "Applying autostash resulted in conflicts", keeps the stash and leaves an
    unmerged index. The stash is the unstaged junk, NOT this run's commit —
    which replayed fine and is pushable. Dropping the day over it would be the
    #82 loss with extra steps, so it publishes and says what it left behind.
    """
    remote, ours = _diverged_clone(tmp_path, their_file="data/base.json",
                                   their_body='[{"id": "theirs"}]')
    (ours / "data" / "base.json").write_text('[{"id": "hand-edited"}]',
                                             encoding="utf-8")
    proc = _run_push(ours)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "chore(pipeline): data" in _remote_subjects(remote)
    assert "left an unmerged index" in proc.stdout
    assert "::error::" not in proc.stdout
    # The step discards the failed RE-APPLY, not the content: the comment in
    # the workflow leans on the stash still holding it, so pin that rather than
    # trusting the sentence.
    assert "autostash" in _git(ours, "stash", "list").stdout
    assert "hand-edited" in _git(ours, "stash", "show", "-p").stdout
    assert _git(ours, "ls-files", "-u").stdout == "", "the unmerged index survived"


def test_an_unapplyable_autostash_does_not_poison_the_remaining_attempts(tmp_path):
    """The compound case, and the one that decides whether the day survives.

    The unmerged index git leaves behind after a failed autostash re-apply is
    not inert: every LATER `git pull` refuses outright ("Pulling is not
    possible because you have unmerged files") and starts no rebase, so it
    arrives at the loop as a not-a-conflict failure. Carry it, and one more
    lost race after the collision spends every remaining attempt on a state
    that cannot resolve itself — the #82 loss again, reached by a longer road.
    So the collision has to be CLEARED, not merely reported: the test that only
    covers "the push right after the collision succeeds" cannot see this.
    """
    remote, ours = _diverged_clone(tmp_path, their_file="data/base.json",
                                   their_body='[{"id": "theirs"}]')
    (ours / "data" / "base.json").write_text('[{"id": "hand-edited"}]',
                                             encoding="utf-8")
    # Refuse the FIRST post-rebase push — the one that lands right after the
    # autostash collision — and accept the next.
    _reject_pushes(remote, times=1)
    proc = _run_push(ours)
    assert proc.returncode == 0, (
        "a lost race after an autostash collision killed the day: "
        + proc.stdout + proc.stderr)
    assert "chore(pipeline): data" in _remote_subjects(remote)
    assert "left an unmerged index" in proc.stdout
    assert "NO rebase was started" not in proc.stdout, (
        "the unmerged index was carried into the next attempt")


# ---------------------------------------------------------------------------
# #84: the push must not publish onto a remote whose history no longer
# contains what this run saw.
#
# Everything above assumes the remote only moves FORWARD during the run. When
# it is reset to an ancestor instead (a commit removed on purpose: a leaked
# secret, bad data), the plain push is an ordinary fast-forward from the older
# tip and quietly puts the removed commit back; a deleted branch is re-created.
# With a new commit on top of the reset tip the retry's `git pull --rebase`
# does NOT replay the removed commit — fork-point drops it — but it publishes
# this run onto the reset history under a green run, which is the same
# decision taken without a human.
#
# The step therefore checks, before every push and before every rebase, that
# the fetched tip still contains BASELINE: the newest `origin/<branch>` this
# checkout observed (its own early sidecar pushes included), which itself must
# contain the OID recorded right after checkout (`RUN_START_OID`). If not, it
# stops red and restores nothing.
# ---------------------------------------------------------------------------


def _run_push_env(repo, extra_env=None, path_prefix=None):
    """`_run_push` with extra environment, e.g. the recorded `RUN_START_OID`.

    A separate helper so `_run_push`'s environment — the one the 12 tests above
    pin, with no `RUN_START_OID` — stays exactly what it was.
    """
    env = dict(os.environ, GITHUB_REF_NAME="main", **GIT_ENV)
    env.pop("RUN_START_OID", None)
    if extra_env:
        env.update(extra_env)
    if path_prefix:
        env["PATH"] = "%s:%s" % (path_prefix, env["PATH"])
    return subprocess.run(
        ["bash", "-e", "-c", _push_tail()], cwd=str(repo),
        capture_output=True, text=True, timeout=120, env=env)


def _rewindable_clone(tmp_path):
    """remote main = A(base) - B(removed); `ours` cloned at B and committed C.

    Returns (remote, seed, ours, {"A": sha, "B": sha}).
    """
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)],
                   check=True, env=dict(os.environ, **GIT_ENV))
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(remote), str(seed)], check=True,
                   env=dict(os.environ, **GIT_ENV))
    (seed / "data").mkdir()
    (seed / "data" / "base.json").write_text("[]", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "base")
    a = _git(seed, "rev-parse", "HEAD").stdout.strip()
    (seed / "data" / "removed.json").write_text('["secret"]', encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "removed")
    b = _git(seed, "rev-parse", "HEAD").stdout.strip()
    _git(seed, "push", "-q", "origin", "main")

    ours = tmp_path / "ours"
    subprocess.run(["git", "clone", "-q", str(remote), str(ours)], check=True,
                   env=dict(os.environ, **GIT_ENV))
    (ours / "data" / "2026-05-14.json").write_text('[{"id": "t_1"}]',
                                                   encoding="utf-8")
    _git(ours, "add", "-A")
    _git(ours, "commit", "-q", "-m", "chore(pipeline): data")
    return remote, seed, ours, {"A": a, "B": b}


def _commit_on(remote, seed, parent, path, body, subject):
    """Put a commit with `parent` into the remote WITHOUT moving its main.

    Returns its sha; the caller decides when main points at it.
    """
    _git(seed, "checkout", "-q", "--detach", parent)
    target = seed / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", subject)
    sha = _git(seed, "rev-parse", "HEAD").stdout.strip()
    _git(seed, "push", "-q", "origin", "HEAD:refs/heads/side")
    _git(remote, "update-ref", "-d", "refs/heads/side")
    return sha


def _set_main(remote, sha):
    """Move (or with None, delete) the remote's main the way a reset would."""
    if sha is None:
        _git(remote, "update-ref", "-d", "refs/heads/main")
    else:
        _git(remote, "update-ref", "refs/heads/main", sha)


def _remote_tip(remote):
    proc = _git(remote, "rev-parse", "--verify", "--quiet", "refs/heads/main",
                check=False)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_shim_before(tmp_path, subcommand, shell_cmd):
    """Like `_git_call_log`, plus: run `shell_cmd` once, just before the FIRST
    `git <subcommand>` the step runs. That is how a remote that moves at an
    exact point in the loop is made — the window the checks are placed for.
    """
    real = shutil.which("git")
    if real is None:
        pytest.skip("git is not installed")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp_path / "git-calls.log"
    mark = tmp_path / ("fired-" + subcommand)
    shim = bindir / "git"
    shim.write_text(
        '#!/bin/sh\n'
        'printf "%%s\\n" "$*" >> "%s"\n'
        'if [ "$1" = "%s" ] && [ ! -e "%s" ]; then\n'
        '  : > "%s"\n'
        '  %s\n'
        'fi\n'
        'exec "%s" "$@"\n' % (log, subcommand, mark, mark, shell_cmd, real),
        encoding="utf-8")
    shim.chmod(0o755)
    return log, str(bindir)


# Annotation words that would name a cause nobody established: the check sees
# only that one OID is not an ancestor of another, not who changed it or when
# (a queued run can start after the reset, and checkout fetches by SHA).
_UNESTABLISHED = ("during this run", "during the run", "force-updated", "admin",
                  "put back what was removed", "rewound")


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "unrecorded"])
def test_a_rewind_to_an_ancestor_is_not_fast_forwarded(tmp_path, recorded):
    """The issue's case. Reset to A, the push A -> A-B-C is a fast-forward and
    puts the removed B back. It must stop instead, say which two OIDs it
    compared, and list what the remote no longer has — in production, where
    RUN_START_OID is always set, and without it."""
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    _set_main(remote, oid["A"])
    log, bindir = _git_call_log(tmp_path)
    extra = {"RUN_START_OID": oid["B"]} if recorded else None
    proc = _run_push_env(ours, extra_env=extra, path_prefix=bindir)
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, "a reset remote was pushed over: " + out
    assert _remote_tip(remote) == oid["A"]
    assert "removed" not in _remote_subjects(remote), "the removed commit came back"
    assert _pushes(log) == 0
    assert "::error::" in proc.stdout
    assert "does not contain" in proc.stdout
    assert oid["A"] in proc.stdout and oid["B"] in proc.stdout
    assert "LOCAL" in proc.stdout
    # What the remote no longer has is listed, so the operator can judge.
    assert "removed" in proc.stdout
    errors = [l for l in proc.stdout.splitlines() if l.startswith("::error::")]
    for word in _UNESTABLISHED:
        assert not any(word in l for l in errors), word


def test_a_rewind_with_a_new_commit_on_top_is_not_published_onto(tmp_path):
    """Reset to A, then D pushed on A. B does NOT come back even before the fix
    (the retry's rebase drops it via fork-point); what goes wrong is that this
    run is published onto the reset history, green. That has to stop too."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    d = _commit_on(remote, seed, oid["A"], "theirs.json", "[]", "theirs")
    _set_main(remote, d)
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, path_prefix=bindir)
    assert proc.returncode != 0, "published onto a reset remote: " + proc.stdout
    assert _remote_tip(remote) == d
    subjects = _remote_subjects(remote)
    assert "chore(pipeline): data" not in subjects
    assert "removed" not in subjects
    assert _pushes(log) == 0
    assert "does not contain" in proc.stdout
    assert "LOCAL" in proc.stdout
    assert "stopped part-way" not in proc.stdout


def test_a_deleted_branch_is_not_recreated(tmp_path):
    """A push to a missing branch creates it. Whether it should exist is a
    human decision; `ls-remote --exit-code` 2 is the evidence it is gone (a
    failed fetch alone cannot tell that from an unreachable remote)."""
    remote, _, ours, _ = _rewindable_clone(tmp_path)
    _set_main(remote, None)
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, path_prefix=bindir)
    assert proc.returncode != 0, "the deleted branch was re-created: " + proc.stdout
    assert _remote_tip(remote) is None
    assert _pushes(log) == 0
    assert "no branch" in proc.stdout
    assert "returned 2" in proc.stdout
    assert "does not contain" not in proc.stdout


def test_a_rewind_already_visible_at_retry_is_not_a_content_conflict(tmp_path):
    """The check before the REBASE. The remote moves to D (a child of A that
    edits the same file as this run) right before the first push, so attempt 0
    is rejected and attempt 1 would rebase onto D and stop on a conflict —
    announced as a hand edit. The check before the pull names what happened."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    d = _commit_on(remote, seed, oid["A"], "data/2026-05-14.json",
                   '[{"id": "conflict"}]', "theirs")
    log, bindir = _git_shim_before(
        tmp_path, "push",
        '"%s" -C "%s" update-ref refs/heads/main %s' % (shutil.which("git"), remote, d))
    proc = _run_push_env(ours, path_prefix=bindir)
    assert proc.returncode != 0
    assert _pushes(log) == 1
    assert "does not contain" in proc.stdout
    assert "stopped part-way" not in proc.stdout, (
        "a reset remote was reported as a rebase conflict")
    assert _remote_tip(remote) == d


def test_a_rewind_that_lands_as_pull_starts_is_not_pushed(tmp_path):
    """The check AFTER the rebase. A forward push makes attempt 0 lose; the
    check before the pull sees that forward tip and passes; the remote is then
    reset to A as the pull starts. The rebase replays this run onto A and a
    push would fast-forward it — only the check before the push stops it.

    This is also the test that pins the fetch's `+`: in this harness (which
    skips the record step) it is the only one where the check's own ref
    already exists and then has to move BACKWARDS. In the workflow the record
    step creates that ref, so every check depends on `+`."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    _set_main(remote, e)
    log, bindir = _git_shim_before(
        tmp_path, "pull",
        '"%s" -C "%s" update-ref refs/heads/main %s'
        % (shutil.which("git"), remote, oid["A"]))
    proc = _run_push_env(ours, path_prefix=bindir)
    assert proc.returncode != 0, "published onto a reset remote: " + proc.stdout
    assert _pushes(log) == 1
    assert _remote_tip(remote) == oid["A"]
    assert "chore(pipeline): data" not in _remote_subjects(remote)


def _sidecar_push(ours):
    """What summarize.py's early push does: commit a sidecar, bare push."""
    (ours / "data" / "pending-batches").mkdir(parents=True, exist_ok=True)
    (ours / "data" / "pending-batches" / "2026-05-14.json").write_text(
        "{}", encoding="utf-8")
    _git(ours, "add", "-A")
    _git(ours, "commit", "-q", "-m", "chore(pipeline): persist pending batch 2026-05-14")
    _git(ours, "push", "-q", "origin", "main")


def _sidecar_then_day_commit(tmp_path):
    """`ours` at B (= the checkout tip), pushes sidecar S, then commits C."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    # _rewindable_clone already committed C; redo it on top of S so the order
    # matches the run: early sidecar push first, the day's commit last.
    _git(ours, "reset", "-q", "--hard", oid["B"])
    _sidecar_push(ours)
    (ours / "data" / "2026-05-14.json").write_text('[{"id": "t_1"}]',
                                                   encoding="utf-8")
    _git(ours, "add", "-A")
    _git(ours, "commit", "-q", "-m", "chore(pipeline): data")
    return remote, ours, oid


def test_a_sidecar_push_then_a_rewind_to_the_checkout_tip_is_not_undone(tmp_path):
    """Why the baseline is the newest tip this checkout observed and not the
    checkout tip alone: the run's own sidecar push S moved the remote past it,
    and a reset back to the checkout tip (removing S) passes a check against
    the checkout tip — and the push then puts S back."""
    remote, ours, oid = _sidecar_then_day_commit(tmp_path)
    _set_main(remote, oid["B"])
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": oid["B"]},
                         path_prefix=bindir)
    assert proc.returncode != 0, "the removed sidecar commit came back: " + proc.stdout
    assert _pushes(log) == 0
    assert _remote_tip(remote) == oid["B"]
    assert not any(s.startswith("chore(pipeline): persist pending batch")
                   for s in _remote_subjects(remote))


def test_the_runs_own_sidecar_push_is_not_a_rewind(tmp_path):
    """The other side: a remote that moved forward by this run's own sidecar
    push is the normal morning and must publish quietly."""
    remote, ours, oid = _sidecar_then_day_commit(tmp_path)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": oid["B"]})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    subjects = _remote_subjects(remote)
    assert "chore(pipeline): data" in subjects
    assert "chore(pipeline): persist pending batch 2026-05-14" in subjects
    assert "::error::" not in proc.stdout


def test_an_unreadable_remote_is_not_called_a_rewind_or_a_deletion(tmp_path):
    """A fetch that fails for network reasons cannot establish a reset, and
    stopping on it would turn a network blip into a lost day — so it warns and
    pushes, and the #82 budget is untouched."""
    remote, _, ours, _ = _rewindable_clone(tmp_path)
    _git(ours, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, path_prefix=bindir)
    assert proc.returncode != 0
    assert _pushes(log) == 4
    assert proc.stdout.count("NO rebase was started") == 3
    assert "could not read" in proc.stdout
    assert "does not contain" not in proc.stdout
    assert "no branch" not in proc.stdout


def test_the_check_is_silent_when_the_remote_has_not_moved(tmp_path):
    """Every quiet morning is this path: one push, nothing announced."""
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": oid["B"]},
                         path_prefix=bindir)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _pushes(log) == 1
    assert "::warning::" not in proc.stdout
    assert "::error::" not in proc.stdout
    assert "chore(pipeline): data" in _remote_subjects(remote)


def test_a_forward_push_during_the_run_still_publishes(tmp_path):
    """#82 still holds with the check in place: forward is not a reset."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    _set_main(remote, e)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": oid["B"]})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    subjects = _remote_subjects(remote)
    assert "chore(pipeline): data" in subjects
    assert "theirs" in subjects
    assert "removed" in subjects


def test_an_unusable_recorded_tip_stops_before_pushing(tmp_path):
    """A recorded OID that is not a commit here cannot anchor anything."""
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": "0" * 40},
                         path_prefix=bindir)
    assert proc.returncode != 0
    assert _pushes(log) == 0
    assert _remote_tip(remote) == oid["B"]
    assert "LOCAL" in proc.stdout


def test_a_recorded_tip_the_tracking_ref_does_not_contain_stops(tmp_path):
    """The tracking ref only moves forward in this job (by its own pushes).
    If it no longer contains the checkout tip, something moved it backwards
    and it cannot serve as the baseline."""
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    tree = _git(ours, "rev-parse", "HEAD^{tree}").stdout.strip()
    stray = _git(ours, "commit-tree", tree, "-p", oid["A"], "-m", "stray").stdout.strip()
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": stray},
                         path_prefix=bindir)
    assert proc.returncode != 0
    assert _pushes(log) == 0
    assert _remote_tip(remote) == oid["B"]


def _non_comment_lines(run):
    return "\n".join(l for l in run.splitlines() if not l.strip().startswith("#"))


def test_the_checkout_tip_is_recorded_before_anything_can_move_it(tmp_path):
    """The recorded OID must come from right after checkout — before the step
    that configures git for the early sidecar commits, and so before anything
    can push or fetch. And the step's shell must actually write the full OID."""
    yaml = pytest.importorskip("yaml")
    path = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")
    with open(path, encoding="utf-8") as fh:
        steps = yaml.safe_load(fh.read())["jobs"]["fetch-and-summarize"]["steps"]
    checkout = next(i for i, s in enumerate(steps)
                    if str(s.get("uses", "")).startswith("actions/checkout"))
    record = steps[checkout + 1]
    run = record.get("run", "")
    assert "RUN_START_OID" in run and "GITHUB_ENV" in run, (
        "the step right after checkout does not record RUN_START_OID")
    identity = next(i for i, s in enumerate(steps)
                    if s.get("name") == "Configure git identity")
    assert checkout + 1 < identity

    commit_run = _non_comment_lines(
        next(s for s in steps if s.get("id") == "commit")["run"])
    assert "RUN_START_OID" in commit_run
    assert "--refmap=" in commit_run
    assert "+refs/heads/${GITHUB_REF_NAME}:refs/daily-batch/remote-tip" in commit_run
    for banned in ("--porcelain", "--force", "force-with-lease"):
        assert banned not in commit_run, banned

    # Run the recording shell for real.
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    env_file = tmp_path / "github_env"
    env_file.write_text("", encoding="utf-8")
    proc = subprocess.run(
        ["bash", "-e", "-c", run], cwd=str(ours), capture_output=True, text=True,
        timeout=60,
        env=dict(os.environ, GITHUB_REF_NAME="main", GITHUB_ENV=str(env_file),
                 **GIT_ENV))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("RUN_START_OID=%s" % oid["B"]) in env_file.read_text(
        encoding="utf-8").splitlines()


def test_the_check_fetch_does_not_move_the_tracking_ref(tmp_path):
    """The check fetches into its own ref with `--refmap=`. Without it a fetch
    from a named remote also updates `origin/<branch>`, which `git pull
    --rebase` uses as its fork-point input — so #82's replay would change."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    _set_main(remote, e)
    seen = tmp_path / "origin-main-at-first-push"
    log, bindir = _git_shim_before(
        tmp_path, "push",
        '"%s" rev-parse refs/remotes/origin/main > "%s"'
        % (shutil.which("git"), seen))
    proc = _run_push_env(ours, path_prefix=bindir)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert seen.read_text(encoding="utf-8").strip() == oid["B"], (
        "the check's fetch moved origin/main")


def test_the_record_step_stops_when_it_cannot_resolve_the_tip(tmp_path):
    """The record step's failure branch: no origin/<branch> to record. It must
    stop loudly and write nothing — the one-line `echo "X=$(git ...)"` form
    would record an empty value and carry on."""
    yaml = pytest.importorskip("yaml")
    path = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")
    with open(path, encoding="utf-8") as fh:
        steps = yaml.safe_load(fh.read())["jobs"]["fetch-and-summarize"]["steps"]
    run = next(s for s in steps
               if s.get("name") == "Record the remote tip this run started from")["run"]
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    repo = tmp_path / "bare-local"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True,
                   env=dict(os.environ, **GIT_ENV))
    env_file = tmp_path / "github_env"
    env_file.write_text("", encoding="utf-8")
    proc = subprocess.run(
        ["bash", "-e", "-c", run], cwd=str(repo), capture_output=True, text=True,
        timeout=60,
        env=dict(os.environ, GITHUB_REF_NAME="main", GITHUB_ENV=str(env_file),
                 **GIT_ENV))
    assert proc.returncode != 0
    assert "::error::" in proc.stdout
    assert "RUN_START_OID=" not in env_file.read_text(encoding="utf-8")


def test_an_undecidable_ancestry_stops_rather_than_pushing(tmp_path):
    """`merge-base --is-ancestor` exiting above 1 (a missing object, say) is
    not an answer. The remote was reachable, so guessing "fine" is exactly
    where an unchecked history gets published."""
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    real = shutil.which("git")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "git-calls.log"
    shim = bindir / "git"
    shim.write_text(
        '#!/bin/sh\n'
        'printf "%%s\\n" "$*" >> "%s"\n'
        'if [ "$1" = "merge-base" ]; then exit 128; fi\n'
        'exec "%s" "$@"\n' % (log, real), encoding="utf-8")
    shim.chmod(0o755)
    proc = _run_push_env(ours, path_prefix=str(bindir))
    assert proc.returncode != 0
    assert _pushes(log) == 0
    assert "could not decide" in proc.stdout
    assert _remote_tip(remote) == oid["B"]


def test_a_commit_taken_in_by_a_retry_and_then_removed_is_not_restored(tmp_path):
    """BASELINE advances to every tip a check has verified. A retry that rebased
    onto someone's E has observed E; if E is then removed (main reset to B),
    a baseline frozen at the start (B) passes the next check and the push
    publishes onto history that no longer has E."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    _set_main(remote, e)
    # Received pushes: the first post-rebase push (attempt 1) is refused.
    _reject_pushes(remote, times=1)
    real = shutil.which("git")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "git-calls.log"
    count = tmp_path / "check-fetches"
    # Before the 4th check fetch (attempt 2's pre-rebase check): reset to B.
    (bindir / "git").write_text(
        '#!/bin/sh\n'
        'printf "%%s\\n" "$*" >> "%s"\n'
        'case "$*" in *"--refmap="*)\n'
        '  N=$(cat "%s" 2>/dev/null || echo 0); N=$((N+1)); echo "$N" > "%s"\n'
        '  if [ "$N" -eq 4 ]; then "%s" -C "%s" update-ref refs/heads/main %s; fi;;\n'
        'esac\n'
        'exec "%s" "$@"\n' % (log, count, count, real, remote, oid["B"], real),
        encoding="utf-8")
    (bindir / "git").chmod(0o755)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": oid["B"]},
                         path_prefix=str(bindir))
    assert proc.returncode != 0, "published onto a reset that removed E: " + proc.stdout
    assert _remote_tip(remote) == oid["B"]
    assert "chore(pipeline): data" not in _remote_subjects(remote)
    assert "does not contain" in proc.stdout
    assert e in proc.stdout


def test_the_record_step_stops_when_the_checkout_tip_was_already_removed(tmp_path):
    """checkout fetches github.sha — main as it was when the run was queued.
    If main was reset past it before the run started, stop before an hour of
    paid work (and before summarize.py's early push could put it back)."""
    yaml = pytest.importorskip("yaml")
    path = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")
    with open(path, encoding="utf-8") as fh:
        steps = yaml.safe_load(fh.read())["jobs"]["fetch-and-summarize"]["steps"]
    run = next(s for s in steps
               if s.get("name") == "Record the remote tip this run started from")["run"]
    remote, _, ours, oid = _rewindable_clone(tmp_path)
    _set_main(remote, oid["A"])
    env_file = tmp_path / "github_env"
    env_file.write_text("", encoding="utf-8")
    proc = subprocess.run(
        ["bash", "-e", "-c", run], cwd=str(ours), capture_output=True, text=True,
        timeout=60,
        env=dict(os.environ, GITHUB_REF_NAME="main", GITHUB_ENV=str(env_file),
                 **GIT_ENV))
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "::error::" in proc.stdout
    assert "does not contain" in proc.stdout
    assert "RUN_START_OID=" not in env_file.read_text(encoding="utf-8")


def _record_step_run():
    yaml = pytest.importorskip("yaml")
    path = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")
    with open(path, encoding="utf-8") as fh:
        steps = yaml.safe_load(fh.read())["jobs"]["fetch-and-summarize"]["steps"]
    return next(s for s in steps
                if s.get("name") == "Record the remote tip this run started from")["run"]


def _run_record_step(repo, tmp_path):
    """Run the record step for real; return (proc, recorded OID or None)."""
    env_file = tmp_path / "github_env"
    env_file.write_text("", encoding="utf-8")
    proc = subprocess.run(
        ["bash", "-e", "-c", _record_step_run()], cwd=str(repo),
        capture_output=True, text=True, timeout=60,
        env=dict(os.environ, GITHUB_REF_NAME="main", GITHUB_ENV=str(env_file),
                 **GIT_ENV))
    recorded = [l.split("=", 1)[1] for l in env_file.read_text(encoding="utf-8").splitlines()
                if l.startswith("RUN_START_OID=")]
    return proc, (recorded[0] if recorded else None)


def test_a_tip_seen_ahead_at_the_start_is_part_of_the_baseline(tmp_path):
    """checkout fetched B, but by the time the run starts main is already at E
    (a child of B) and the record step verifies E. A later reset back to B
    removes E — which this run observed — so it must stop, not compare against
    the older tracking ref."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    _set_main(remote, e)
    proc, recorded = _run_record_step(ours, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    _set_main(remote, oid["B"])
    log, bindir = _git_call_log(tmp_path)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": recorded},
                         path_prefix=bindir)
    assert proc.returncode != 0, "a reset that removed the start tip was pushed over: " + proc.stdout
    assert _pushes(log) == 0
    assert _remote_tip(remote) == oid["B"]
    assert "does not contain" in proc.stdout


def test_a_tip_seen_ahead_at_the_start_still_publishes(tmp_path):
    """The ordinary side of the same case: main was ahead of the checkout at
    the start and stays there. That is a forward move and must publish."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    _set_main(remote, e)
    proc, recorded = _run_record_step(ours, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": recorded})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    subjects = _remote_subjects(remote)
    assert "chore(pipeline): data" in subjects and "theirs" in subjects
    assert "::error::" not in proc.stdout


def test_a_commit_the_pull_itself_took_in_and_then_removed_is_not_restored(tmp_path):
    """The fourth and last place this step reads the remote: the retry's own
    `git pull`. P lands on top of E right as the pull starts, the rebase takes
    it in, and main is reset back to E before the check that follows. Against
    a baseline that never saw P, that check passes and the push — HEAD now on
    top of P — fast-forwards P back."""
    remote, seed, ours, oid = _rewindable_clone(tmp_path)
    e = _commit_on(remote, seed, oid["B"], "theirs.json", "[]", "theirs")
    p = _commit_on(remote, seed, e, "pulled.json", "[]", "pulled-then-removed")
    _set_main(remote, e)
    real = shutil.which("git")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "git-calls.log"
    count = tmp_path / "check-fetches"
    mark = tmp_path / "pulled"
    # Before the first pull: main -> P. Before the 3rd check fetch (attempt
    # 1's post-rebase check): main back to E.
    (bindir / "git").write_text(
        '#!/bin/sh\n'
        'printf "%%s\\n" "$*" >> "%s"\n'
        'if [ "$1" = "pull" ] && [ ! -e "%s" ]; then : > "%s"; "%s" -C "%s" update-ref refs/heads/main %s; fi\n'
        'case "$*" in *"--refmap="*)\n'
        '  N=$(cat "%s" 2>/dev/null || echo 0); N=$((N+1)); echo "$N" > "%s"\n'
        '  if [ "$N" -eq 3 ]; then "%s" -C "%s" update-ref refs/heads/main %s; fi;;\n'
        'esac\n'
        'exec "%s" "$@"\n'
        % (log, mark, mark, real, remote, p, count, count, real, remote, e, real),
        encoding="utf-8")
    (bindir / "git").chmod(0o755)
    proc = _run_push_env(ours, extra_env={"RUN_START_OID": oid["B"]},
                         path_prefix=str(bindir))
    assert mark.exists(), "the scenario never reached a pull"
    assert proc.returncode != 0, "a commit the pull took in was published back: " + proc.stdout
    assert _remote_tip(remote) == e
    assert "pulled-then-removed" not in _remote_subjects(remote)
    assert "does not contain" in proc.stdout
