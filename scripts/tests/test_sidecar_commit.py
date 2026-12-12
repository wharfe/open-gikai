"""Guards for the early-sidecar-commit safety net (#49).

The net exists so that a job killed mid-poll does not orphan an already-paid-for
batch. In CI it had never once fired: ``git config user.name/email`` only ran in
the later "Commit and push data" step, so every ``git commit`` here exited 128 —
and the failure was logged at warning level, inside a run that GitHub still
painted green.

These tests pin the two things that made that invisible: a failed *commit* (the
net is not armed) must be distinguishable from a failed *push* (the net is
armed, the sidecar just has not left the runner yet), and neither may be
swallowed silently in CI. The commit branch annotates at ``::error::`` — the
same level the stale-schema guard uses — because "already-paid-for batch will
be lost" is not a yellow-triangle fact, and a ``::warning::`` among the
warnings a normal run already emits is how the original bug hid.
"""

import os
import shutil
import subprocess

import pytest

import summarize


class _FakeGit:
    """Records git argv and fails whichever subcommand a test names."""

    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def __call__(self, argv, *args, **kwargs):
        self.calls.append(argv[1])
        if argv[1] == self.fail_on:
            raise subprocess.CalledProcessError(128, argv)
        return None


@pytest.fixture
def in_ci(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")


def test_successful_commit_pushes_and_stays_quiet(monkeypatch, capsys, caplog):
    git = _FakeGit()
    monkeypatch.setattr(summarize.subprocess, "run", git)

    with caplog.at_level("INFO"):
        summarize._git_commit_sidecar("data/pending-batches/2026-05-14.json", "2026-05-14")

    assert git.calls == ["add", "commit", "push"]
    assert "::" not in capsys.readouterr().out
    assert "Early-committed sidecar" in caplog.text


def test_failed_commit_is_an_error_and_skips_the_push(monkeypatch, capsys, caplog, in_ci):
    """The #49 case. The batch is already submitted, so a dead net means the
    spend is unrecoverable if the job dies — this cannot be a quiet warning."""
    git = _FakeGit(fail_on="commit")
    monkeypatch.setattr(summarize.subprocess, "run", git)

    with caplog.at_level("INFO"):
        summarize._git_commit_sidecar("data/pending-batches/2026-05-14.json", "2026-05-14")

    assert git.calls == ["add", "commit"]          # no pointless push after
    assert any(r.levelname == "ERROR" for r in caplog.records)
    assert "::error::" in capsys.readouterr().out


def test_failed_add_is_reported_as_a_dead_net_not_as_a_commit_failure(
    monkeypatch, capsys, caplog, in_ci
):
    """`git add` failing has the same consequence as `git commit` failing, but
    saying "commit failed" sends the operator to look at the wrong step."""
    git = _FakeGit(fail_on="add")
    monkeypatch.setattr(summarize.subprocess, "run", git)

    with caplog.at_level("INFO"):
        summarize._git_commit_sidecar("data/pending-batches/2026-05-14.json", "2026-05-14")

    assert git.calls == ["add"]
    assert any(r.levelname == "ERROR" for r in caplog.records)
    out = capsys.readouterr().out
    assert "::error::" in out
    assert "stage failed" in out


def test_failed_push_is_reported_but_not_escalated(monkeypatch, capsys, caplog, in_ci):
    """A push race with a concurrent run still leaves the sidecar committed
    locally, so the run's final push carries it. Different severity, and the
    log has to say which one happened."""
    git = _FakeGit(fail_on="push")
    monkeypatch.setattr(summarize.subprocess, "run", git)

    with caplog.at_level("INFO"):
        summarize._git_commit_sidecar("data/pending-batches/2026-05-14.json", "2026-05-14")

    assert git.calls == ["add", "commit", "push"]
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    assert "push failed" in caplog.text
    out = capsys.readouterr().out
    assert "::warning::" in out
    assert "::error::" not in out


def test_no_github_annotation_outside_ci(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(summarize.subprocess, "run", _FakeGit(fail_on="commit"))

    summarize._git_commit_sidecar("data/pending-batches/2026-05-14.json", "2026-05-14")

    assert capsys.readouterr().out == ""


# --------------------------------------------------------------------------
# #148: the early push must not put back a commit someone removed.
#
# Real git from here on. A plain `git push` after the remote was reset to an
# ancestor is an ordinary fast-forward, so what is being tested is git's
# behaviour and a fake would only restate the assumption.
# --------------------------------------------------------------------------

PENDING = "data/pending-batches"


class _Run:
    """A checkout mid-run, its remote, and a second clone playing the human."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.remote = tmp_path / "remote.git"
        self.human = tmp_path / "human"
        self.ours = tmp_path / "ours"
        self.log = tmp_path / "git-calls.log"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main",
                        str(self.remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(self.remote),
                        str(self.human)], check=True)
        self.git(self.human, "checkout", "-q", "-B", "main")
        self.base = self.human_commit("base")
        self.removed = self.human_commit("to-be-removed")
        subprocess.run(["git", "clone", "-q", str(self.remote),
                        str(self.ours)], check=True)
        (self.ours / PENDING).mkdir(parents=True)
        monkeypatch.setenv("RUN_START_OID", self.removed)

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def human_commit(self, name):
        (self.human / name).write_text(name, encoding="utf-8")
        self.git(self.human, "add", "-A")
        self.git(self.human, "commit", "-q", "-m", name)
        self.git(self.human, "push", "-q", "--force", "origin", "main")
        return self.git(self.human, "rev-parse", "HEAD")

    def rewind(self, oid):
        self.git(self.human, "reset", "-q", "--hard", oid)
        self.git(self.human, "push", "-q", "--force", "origin", "main")

    def tip(self):
        return self.git(self.remote, "rev-parse", "main")

    def tracking(self):
        return self.git(self.ours, "rev-parse", "refs/remotes/origin/main")

    def write_sidecar(self, date):
        path = "%s/%s.json" % (PENDING, date)
        (self.ours / path).write_text("{}", encoding="utf-8")
        return path

    def sidecar(self, date="2026-05-14"):
        summarize._git_commit_sidecar(self.write_sidecar(date), date)

    def committed(self, date="2026-05-14"):
        return "%s/%s.json" % (PENDING, date) in self.git(
            self.ours, "ls-tree", "-r", "--name-only", "HEAD")

    def shim(self, cases=""):
        """Log every git call the code makes; `cases` are sh `case` arms that
        override chosen ones."""
        real = shutil.which("git")
        bindir = self.tmp_path / "bin"
        bindir.mkdir()
        shim = bindir / "git"
        shim.write_text(
            '#!/bin/sh\nprintf "%%s\\n" "$*" >> "%s"\ncase "$*" in\n%s\nesac\n'
            'exec "%s" "$@"\n' % (self.log, cases, real), encoding="utf-8")
        shim.chmod(0o755)
        self.monkeypatch.setenv(
            "PATH", "%s%s%s" % (bindir, os.pathsep, os.environ["PATH"]))

    def pushes(self):
        return [l for l in self.log.read_text(encoding="utf-8").splitlines()
                if l.split()[0] == "push"]

    def final_push(self):
        """The workflow's own final push, sliced out of the YAML."""
        from tests.test_push_race import _push_tail
        return subprocess.run(["bash", "-e", "-c", _push_tail()],
                              cwd=str(self.ours), capture_output=True,
                              text=True, timeout=120)


@pytest.fixture
def run(tmp_path, monkeypatch, in_ci):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    # Everything in one place on purpose: _git_commit_sidecar works on the
    # cwd, so a test that forgot the chdir would commit to THIS repo.
    for key, value in {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
        "GITHUB_REF_NAME": "main",
    }.items():
        monkeypatch.setenv(key, value)
    r = _Run(tmp_path, monkeypatch)
    monkeypatch.chdir(r.ours)
    return r


def test_a_rewound_remote_is_not_pushed_to(run, capsys):
    """The #148 case: the push would succeed and bring the commit back."""
    run.rewind(run.base)

    run.sidecar()

    assert run.tip() == run.base, "the removed commit is back on the remote"
    assert run.committed(), "the sidecar must stay committed locally"
    out = capsys.readouterr().out
    assert "::error::" in out
    assert run.base in out and run.removed in out
    assert "batch id was logged at submission" in out


def test_a_remote_rebuilt_with_another_commit_is_not_pushed_to(run, capsys):
    """git itself refuses this push, so the remote proves nothing here: what
    matters is that it is not attempted and is reported as an error."""
    run.rewind(run.base)
    rebuilt = run.human_commit("rebuilt")
    run.shim()

    run.sidecar()

    assert run.pushes() == []
    assert run.tip() == rebuilt
    assert "::error::" in capsys.readouterr().out


def test_a_deleted_branch_is_not_recreated(run, capsys):
    run.git(run.remote, "update-ref", "-d", "refs/heads/main")

    run.sidecar()

    assert run.git(run.remote, "for-each-ref", "refs/heads") == ""
    assert run.committed()
    assert "::error::" in capsys.readouterr().out


def test_an_unmoved_remote_takes_every_sidecar_quietly(run, capsys):
    run.sidecar("2026-05-14")
    run.sidecar("2026-05-15")

    assert run.tip() == run.git(run.ours, "rev-parse", "HEAD")
    assert "::" not in capsys.readouterr().out


def test_removing_only_this_runs_own_sidecar_is_noticed(run, capsys):
    """RUN_START_OID alone as the baseline would let this one through."""
    run.sidecar("2026-05-14")
    run.rewind(run.removed)

    run.sidecar("2026-05-15")

    assert run.tip() == run.removed
    assert "::error::" in capsys.readouterr().out


def test_a_start_tip_newer_than_the_checkout_is_the_baseline(
    run, capsys, monkeypatch
):
    """main had moved past github.sha before the run started: the recorded tip
    is ahead of the tracking ref, and removing it must not pass."""
    ahead = run.human_commit("ahead-at-start")
    run.git(run.ours, "fetch", "-q", "--refmap=", "origin",
            "+refs/heads/main:refs/daily-batch/remote-tip")
    monkeypatch.setenv("RUN_START_OID", ahead)
    run.rewind(run.removed)

    run.sidecar()

    assert run.tip() == run.removed
    assert "::error::" in capsys.readouterr().out


def test_someone_elses_commit_seen_then_removed_does_not_cost_the_day(
    run, capsys
):
    """It was never in this run's HEAD, so no push here can restore it. The
    early check must not make the final push stop over it."""
    run.human_commit("theirs")
    run.sidecar("2026-05-14")          # sees `theirs`, loses the push to it
    assert run.tracking() == run.removed
    run.rewind(run.removed)
    run.human_commit("theirs-amended")

    run.sidecar("2026-05-15")
    final = run.final_push()

    assert final.returncode == 0, final.stdout + final.stderr
    assert "::error::" not in capsys.readouterr().out
    files = run.git(run.remote, "ls-tree", "-r", "--name-only", "main").split()
    assert "theirs-amended" in files and "theirs" not in files
    for date in ("2026-05-14", "2026-05-15"):
        assert "%s/%s.json" % (PENDING, date) in files


def test_a_push_lost_to_someone_else_still_reaches_the_final_push(run, capsys):
    """The early check must not cost the final rebase a commit."""
    run.sidecar("2026-05-14")
    run.git(run.human, "pull", "-q", "origin", "main")
    theirs = run.human_commit("theirs")
    run.sidecar("2026-05-15")
    assert run.tip() == theirs
    out = capsys.readouterr().out
    assert "::warning::" in out and "::error::" not in out

    final = run.final_push()

    assert final.returncode == 0, final.stdout + final.stderr
    files = run.git(run.remote, "ls-tree", "-r", "--name-only", "main")
    for name in ("theirs", "2026-05-14.json", "2026-05-15.json"):
        assert name in files


def test_a_failed_fetch_alone_warns_and_pushes(run, capsys):
    """Same rule as the final push: unreadable is not evidence of a rewind."""
    run.shim("fetch*) exit 128;;")

    run.sidecar()

    assert run.tip() == run.git(run.ours, "rev-parse", "HEAD")
    out = capsys.readouterr().out
    assert "::warning::" in out and "could not read" in out
    assert "::error::" not in out


@pytest.mark.parametrize("which", ["baseline", "tip", "decode"])
def test_an_undecidable_check_does_not_push_or_raise(run, capsys, which):
    start = run.removed
    theirs = run.human_commit("theirs")
    run.shim({
        # One comparison each: failing both would let either one hide a
        # missing guard on the other.
        "baseline": 'merge-base*"%s %s") exit 128;;' % (start, start),
        "tip": 'merge-base*"%s %s") exit 128;;' % (start, theirs),
        "decode": "rev-parse*) printf '\\377\\376'; exit 0;;",
    }[which])

    run.sidecar()

    assert run.pushes() == []
    assert run.committed()
    out = capsys.readouterr().out
    assert "::error::" in out
    # Nothing was established about the history here.
    assert "does not contain" not in out


@pytest.mark.parametrize("env", [
    {"RUN_START_OID": "0" * 40},
    {"GITHUB_REF_NAME": ""},
    {"GITHUB_REF_NAME": "no-such-branch"},
])
def test_a_missing_baseline_does_not_push(run, capsys, monkeypatch, env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    run.shim()

    run.sidecar()

    assert run.pushes() == []
    assert run.committed()
    assert "::error::" in capsys.readouterr().out


def test_two_unrelated_observations_are_not_a_baseline(run, capsys, monkeypatch):
    run.git(run.ours, "checkout", "-q", "-b", "stray", run.base)
    run.git(run.ours, "commit", "-q", "--allow-empty", "-m", "stray")
    monkeypatch.setenv("RUN_START_OID", run.git(run.ours, "rev-parse", "HEAD"))
    run.git(run.ours, "checkout", "-q", "main")
    run.shim()

    run.sidecar()

    assert run.pushes() == []
    assert "have diverged" in capsys.readouterr().out


def test_without_a_recorded_start_the_push_is_unchecked(run, monkeypatch):
    """Outside the workflow nothing recorded a start; behaviour is unchanged."""
    monkeypatch.setenv("RUN_START_OID", "")
    run.shim()

    run.sidecar()

    calls = run.log.read_text(encoding="utf-8").splitlines()
    assert [c.split()[0] for c in calls] == ["add", "commit", "push"]


@pytest.mark.parametrize("step", ["add", "commit", "push"])
def test_git_that_cannot_start_does_not_raise(monkeypatch, step):
    monkeypatch.delenv("RUN_START_OID", raising=False)

    def missing(argv, *args, **kwargs):
        if argv[1] == step:
            raise FileNotFoundError("git")

    monkeypatch.setattr(summarize.subprocess, "run", missing)

    summarize._git_commit_sidecar("data/pending-batches/x.json", "2026-05-14")


def test_git_that_cannot_start_during_the_check_does_not_raise(
    run, capsys, monkeypatch
):
    real = subprocess.run
    calls = []

    def no_fetch(argv, *args, **kwargs):
        calls.append(argv[1])
        if argv[1] == "fetch":
            raise FileNotFoundError("git")
        return real(argv, *args, **kwargs)

    monkeypatch.setattr(summarize.subprocess, "run", no_fetch)

    run.sidecar()

    assert "fetch" in calls and "push" not in calls
    assert "the check itself failed" in capsys.readouterr().out
