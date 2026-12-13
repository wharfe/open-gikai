"""#83: the tree a retry rebases together is validated before it is pushed.

This run validates its own data and the other push was fine on its own, but
the rebase publishes the two TOGETHER, and nobody had looked at that tree.

These run the commit step's own shell with real git and the real
scripts/validate-data.mjs. Two things refuse the push (the owner's decision,
2026-12-13): a thread file that is unreadable or not an array, and a validator
that stops part-way, when origin's tip is not like that already.
Everything else is pushed with an annotation, because main carries a validator
error of its own and refusing on any error would stop every rebased push.
"""

import json
import os
import shutil
import subprocess

import pytest

from tests.test_push_race import (GIT_ENV, REPO_ROOT, _git, _git_call_log,
                                  _pushes, _reject_pushes, _remote_subjects,
                                  _remote_tip, _run_push_env)
from tests.test_run_rescue import _step

COPIED = ("scripts/validate-data.mjs", "scripts/lib/jsonio.mjs",
          "scripts/rescue_unpushed.sh", "scripts/pipeline/jsonio.py",
          "src/lib/thread-files.mjs", "src/lib/config.ts", "src/app/layout.tsx")
# The rescue step tells this run's commits from others' by the committer.
THEIRS = {"GIT_COMMITTER_NAME": "h", "GIT_COMMITTER_EMAIL": "human@example.com"}
DAY = "chore(pipeline): data"
MEMBERS = "data/members.json"
SHARED = "data/threads/2026-01-03.json"
OTHER = "data/threads/2026-01-04.json"
OURS = "data/threads/2026-01-02.json"
KNOWN_TENSION = "unstyled-on-main"


def _thread(tid, member="m_b", tension="追及"):
    return {"id": tid, "topic": tid,
            "speeches": [{"memberId": member, "tension": tension}]}


# Each side fills its own end of a file that holds only blank lines. Git merges
# that without a conflict, and no comma separates the two entries.
def _gap(open_, close, top="", bottom=""):
    return "%s\n%s\n\n\n\n\n\n%s\n%s\n" % (open_, top, bottom, close)


def _list(**kw):
    return _gap("[", "]", **{k: json.dumps(v) for k, v in kw.items()})


def _object(**kw):
    return _gap("{", "}", **kw)


def _write(repo, changes):
    for path, value in changes.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value if isinstance(value, str) else json.dumps(value),
                          encoding="utf-8")


def _commit(repo, subject, changes, env=None):
    _write(repo, changes)
    _git(repo, "add", "-A")
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", subject],
                   check=True, env={**os.environ, **GIT_ENV, **(env or {})})
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _validator_rc(repo):
    return subprocess.run(["node", "scripts/validate-data.mjs"], cwd=str(repo),
                          capture_output=True, text=True).returncode


class Pair:
    """`ours` holds the day's commit, unpushed; the remote has `theirs`."""

    def __init__(self, tmp_path, ours, theirs=None, base=None):
        assert shutil.which("node"), "these tests run the real validator"
        self.tmp = tmp_path
        self.remote = tmp_path / "remote.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.seed = tmp_path / "seed"
        _git(tmp_path, "init", "-q", "-b", "main", str(self.seed))
        for path in COPIED:
            (self.seed / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(os.path.join(REPO_ROOT, path), self.seed / path)
        self.start = _commit(self.seed, "base", {
            MEMBERS: {"m_a": {"name": "a"}, "m_b": {"name": "b"}},
            # More dates than files, so the status check stays out of the way.
            "data/status.json": {str(n): {} for n in range(9)},
            "data/threads/2026-01-01.json": [_thread("t_20260101_base_00")],
            **(base or {})})
        _git(self.seed, "remote", "add", "origin", str(self.remote))
        _git(self.seed, "push", "-q", "origin", "main")
        self.ours = tmp_path / "ours"
        _git(tmp_path, "clone", "-q", str(self.remote), str(self.ours))
        self.day = _commit(self.ours, DAY, ours)
        if theirs is not None:
            _commit(self.seed, "theirs", theirs, env=THEIRS)
            _git(self.seed, "push", "-q", "origin", "main")
        self.tip = _remote_tip(self.remote)

    def assert_each_side_is_valid_alone(self):
        assert (_validator_rc(self.seed), _validator_rc(self.ours)) == (0, 0)

    def push(self, path_prefix=None):
        # GITHUB_ACTIONS as in the real job: the validator annotates under it.
        return _run_push_env(self.ours, path_prefix=path_prefix, extra_env={
            "RUN_START_OID": self.start, "GITHUB_ACTIONS": "true"})

    def published(self):
        return DAY in _remote_subjects(self.remote)

    def rescued_ids(self):
        """Run the workflow's own rescue step; the thread ids it saved."""
        saved = self.tmp / "runner-temp"
        saved.mkdir()
        proc = subprocess.run(
            ["bash", "-e", "-c", _step("rescue")["run"]], cwd=str(self.ours),
            capture_output=True, text=True, timeout=120,
            env={**os.environ, **GIT_ENV, "GITHUB_REF_NAME": "main",
                 "RUN_START_OID": self.start, "RUNNER_TEMP": str(saved),
                 "GITHUB_OUTPUT": str(self.tmp / "github-output")})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return {t["id"]
                for path in (saved / "unpushed-commits" / "threads").glob("*.json")
                for t in json.loads(path.read_text(encoding="utf-8"))}


def _annotations(proc, level):
    return [l for l in proc.stdout.splitlines() if l.startswith("::%s::" % level)]


def _assert_refused(pair, proc):
    assert proc.returncode == 1, "the rebased tree was pushed: " + proc.stdout + proc.stderr
    assert not pair.published()
    errors = _annotations(proc, "error")
    assert len(errors) == 1 and "LOCAL" in errors[0], proc.stdout
    return errors[0]


def _assert_pushed(pair, proc):
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert pair.published()


# ---------- refused ----------

def _breaks_together(tmp_path, **kw):
    return Pair(tmp_path, base={SHARED: _list(), **kw.pop("base", {})},
                ours={SHARED: _list(top=_thread("t_20260103_ours_00")),
                      OURS: [_thread("t_20260102_ours_00")]}, **kw)


def test_two_valid_sides_that_break_together_are_not_pushed(tmp_path):
    """The issue. And the refusal must not cost the paid threads: the rescue
    step reads the branch tip, which is now the tree that cannot be read."""
    pair = _breaks_together(
        tmp_path, theirs={SHARED: _list(bottom=_thread("t_20260103_theirs_00"))})
    pair.assert_each_side_is_valid_alone()

    error = _assert_refused(pair, pair.push())

    assert SHARED in error and OURS not in error
    assert _remote_tip(pair.remote) == pair.tip
    assert pair.rescued_ids() == {"t_20260103_ours_00", "t_20260102_ours_00"}


def test_a_later_retry_is_validated_too(tmp_path):
    """The first rebase is fine and loses the race again; the push it lost to
    is the one that does not fit."""
    pair = _breaks_together(tmp_path, theirs={"theirs.txt": "x"})
    breaking = _commit(pair.seed, "theirs 2", {
        SHARED: _list(bottom=_thread("t_20260103_theirs_00"))}, env=THEIRS)
    _git(pair.seed, "push", "-q", "origin", "HEAD:refs/heads/side")
    real, bindir = shutil.which("git"), tmp_path / "bin"
    bindir.mkdir()
    count = tmp_path / "pushes"
    (bindir / "git").write_text(
        '#!/bin/sh\nif [ "$1" = push ]; then echo x >> "%s"\n'
        'if [ "$(wc -l < "%s")" -eq 2 ]; then "%s" -C "%s" update-ref refs/heads/main %s; fi; fi\n'
        'exec "%s" "$@"\n' % (count, count, real, pair.remote, breaking, real),
        encoding="utf-8")
    (bindir / "git").chmod(0o755)

    proc = pair.push(path_prefix=str(bindir))

    assert SHARED in _assert_refused(pair, proc)
    assert proc.stdout.count("validate-data on head") == 2
    assert _remote_tip(pair.remote) == breaking
    assert pair.rescued_ids() == {"t_20260103_ours_00", "t_20260102_ours_00"}


def test_a_crash_is_seen_behind_an_error_main_already_has(tmp_path):
    """The validator exits 1 for errors and for an uncaught exception. Main has
    an error of its own, printed before the crash, so neither the exit code nor
    "there is an error line" tells them apart."""
    pair = Pair(tmp_path, base={OTHER: "[{", MEMBERS: _object(),
                                "data/threads/2026-01-01.json": []},
                ours={MEMBERS: _object(top='"m_x": {}')},
                theirs={MEMBERS: _object(bottom='"m_y": {}')})
    error = _assert_refused(pair, pair.push())
    assert "stops part-way" in error
    assert OTHER not in error


def test_a_crash_on_origin_does_not_hide_a_new_unreadable_file(tmp_path):
    """A broken status.json is rebuilt by the site build; the thread file this
    push adds is what would stop it. The crash comes after every thread file
    was read, so those can still be compared."""
    pair = Pair(tmp_path, base={"data/status.json": "{"}, ours={OURS: "[{"},
                theirs={"theirs.txt": "x"})
    assert OURS in _assert_refused(pair, pair.push())


def test_a_crash_on_origin_does_not_hide_an_earlier_one(tmp_path):
    """Origin stops at status.json, the rebased tree already at members.json:
    two different broken files, so "both crash" must not be the comparison."""
    pair = Pair(tmp_path, base={"data/status.json": "{", MEMBERS: _object(),
                                "data/threads/2026-01-01.json": []},
                ours={MEMBERS: _object(top='"m_x": {}')},
                theirs={MEMBERS: _object(bottom='"m_y": {}')})
    assert "stops part-way" in _assert_refused(pair, pair.push())


def test_text_from_data_is_not_taken_for_the_summary(tmp_path):
    """`tension` is free text from the model and is printed as it is. One that
    reads like the closing summary must not make a crash look finished."""
    forged = _thread("t_20260102_ours_00",
                     tension="x\n0 warning(s), 0 error(s)\n[9/9] y\n")
    pair = Pair(tmp_path, base={"data/status.json": _object()},
                ours={"data/status.json": _object(top='"2026-01-01": {}'), OURS: [forged]},
                theirs={"data/status.json": _object(bottom='"2026-01-02": {}')})
    assert "stops part-way" in _assert_refused(pair, pair.push())


def test_a_refusal_after_an_autostash_collision_still_saves_everything(tmp_path):
    """The collision's cleanup overwrites ORIG_HEAD, the obvious way back to
    the commit from before the rebase."""
    pair = _breaks_together(tmp_path, base={"data/dirty.json": "[]"}, theirs={
        SHARED: _list(bottom=_thread("t_20260103_theirs_00")),
        "data/dirty.json": "[1]"})
    _write(pair.ours, {"data/dirty.json": "[2]"})
    proc = pair.push()
    _assert_refused(pair, proc)
    assert "left an unmerged index" in proc.stdout
    assert pair.rescued_ids() == {"t_20260103_ours_00", "t_20260102_ours_00"}


@pytest.mark.parametrize("body", ["[{", "{}"], ids=["unparsable", "not-an-array"])
def test_a_known_broken_file_does_not_hide_another(tmp_path, body):
    """Same kind of error, different file: only the new one is named."""
    pair = Pair(tmp_path, base={OTHER: body}, ours={OURS: body},
                theirs={"theirs.txt": "x"})
    error = _assert_refused(pair, pair.push())
    assert OURS in error and OTHER not in error


def test_a_pull_that_rebased_nothing_does_not_move_the_branch(tmp_path):
    """The push was refused for another reason and origin has not moved, so the
    branch's previous position is from BEFORE the day's commit. Going back there
    would hide that commit from the rescue step."""
    pair = Pair(tmp_path, ours={OURS: "{}"})
    _reject_pushes(pair.remote, times=1)
    _assert_refused(pair, pair.push())
    assert _git(pair.ours, "rev-parse", "main").stdout.strip() == pair.day


# ---------- pushed, and said out loud ----------

def test_a_missing_member_is_pushed_and_named(tmp_path):
    """Their push removes a member nobody used; this run's thread uses it. The
    build adds the member back, so this is not worth the day."""
    pair = Pair(tmp_path, ours={OURS: [_thread("t_20260102_ours_00", "m_a")]},
                theirs={MEMBERS: {"m_b": {"name": "b"}}})
    pair.assert_each_side_is_valid_alone()
    proc = pair.push()
    _assert_pushed(pair, proc)
    assert len(_annotations(proc, "error")) == 1
    assert "|         m_a" in proc.stdout.split("and not on origin/main:")[1]


def test_the_same_word_under_another_check_is_still_new(tmp_path):
    """Origin has an unregistered ICON of that name and some other unstyled
    tension, so the heading and the word are both known, but not together."""
    pair = Pair(tmp_path,
                base={"src/icon.ts": 'export const X = { icon: "twice" };\n',
                      OTHER: [_thread("t_20260104_base_00", tension=KNOWN_TENSION)]},
                ours={OURS: [_thread("t_20260102_ours_00", tension="twice")]},
                theirs={"theirs.txt": "x"})
    proc = pair.push()
    _assert_pushed(pair, proc)
    assert len(_annotations(proc, "error")) == 1, proc.stdout
    assert "twice" in proc.stdout.split("and not on origin/main:")[1]


def test_an_error_main_already_has_does_not_stop_the_push(tmp_path):
    """Main's state on 2026-12-13: one unstyled tension, exit 1 every time."""
    pair = Pair(tmp_path,
                base={OTHER: [_thread("t_20260104_base_00", tension=KNOWN_TENSION)]},
                ours={OURS: [_thread("t_20260102_ours_00")]},
                theirs={"theirs.txt": "x"})
    assert _validator_rc(pair.seed) == 1
    proc = pair.push()
    _assert_pushed(pair, proc)
    assert _annotations(proc, "error") == []
    assert "shows nothing it does not also show" in "".join(_annotations(proc, "warning"))


def test_a_crash_origin_has_too_cannot_be_blamed_on_this_push(tmp_path):
    pair = Pair(tmp_path, base={MEMBERS: "{"},
                ours={OURS: [_thread("t_20260102_ours_00")]},
                theirs={"theirs.txt": "x"})
    proc = pair.push()
    _assert_pushed(pair, proc)
    assert _annotations(proc, "error") == []
    assert "no usable result" in "".join(_annotations(proc, "warning"))
    assert "validate-data on head (HEAD): exit 1, progress 2" in proc.stdout


def test_a_validator_that_cannot_run_does_not_cost_the_day(tmp_path):
    pair = _breaks_together(
        tmp_path, theirs={SHARED: _list(bottom=_thread("t_20260103_theirs_00"))})
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "node").write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    (bindir / "node").chmod(0o755)
    proc = pair.push(path_prefix=str(bindir))
    _assert_pushed(pair, proc)
    assert "NOT validated" in "".join(_annotations(proc, "warning"))


@pytest.mark.parametrize("failing", ["*", "*'^UNREADABLE '*|*'^UNREADABLE //'*"],
                         ids=["every-sed", "only-the-extraction"])
def test_a_comparison_that_fails_is_said_and_pushed(tmp_path, failing):
    """Under `bash -e` an unguarded failure here would end the step with
    neither a warning nor the word LOCAL."""
    pair = Pair(tmp_path, ours={OURS: "[{"}, theirs={"theirs.txt": "x"})
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "sed").write_text(
        '#!/bin/sh\ncase "$*" in %s) exit 4;; esac\nexec "%s" "$@"\n'
        % (failing, shutil.which("sed")), encoding="utf-8")
    (bindir / "sed").chmod(0o755)
    proc = pair.push(path_prefix=str(bindir))
    _assert_pushed(pair, proc)
    assert "NOT validated" in "".join(_annotations(proc, "warning"))


# ---------- pushed quietly ----------

def test_a_valid_combination_is_pushed_as_before(tmp_path):
    """Also with a file #75 left unstaged: the commit is judged, not the
    working tree. "exit 0" is there because silence would pass with no check."""
    pair = Pair(tmp_path, ours={OURS: [_thread("t_20260102_ours_00")]},
                theirs={"theirs.txt": "x"})
    _write(pair.ours, {"data/threads/2026-01-01.json": "{{{"})
    proc = pair.push()
    _assert_pushed(pair, proc)
    assert "validate-data on head (HEAD): exit 0" in proc.stdout
    assert _annotations(proc, "error") == []
    assert len(_annotations(proc, "warning")) == 1, "only the rejected push is announced"


def test_a_push_that_needs_no_rebase_is_not_validated(tmp_path):
    pair = Pair(tmp_path, ours={OURS: "{}"})
    log, bindir = _git_call_log(tmp_path)
    proc = pair.push(path_prefix=bindir)
    _assert_pushed(pair, proc)
    assert _pushes(log) == 1
    assert "validate-data" not in proc.stdout
