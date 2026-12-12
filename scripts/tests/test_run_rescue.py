"""#149: a run that stops without pushing must leave its paid work restorable.

When the commit step refuses to push (#84) or cannot (#82), its commits exist
only on a runner that is about to be destroyed. These run the workflow's OWN
shell — the push tail that stops, then the rescue step — against a scratch repo
with a real remote, delete that repo, and restore into a fresh clone from the
saved directory alone. What matters is what comes back, not what the YAML says.

Two ways of getting this wrong look right. Saving the commits (a bundle, or
patches) either fails to apply once the remote was reset or carries the removed
commit into a public artifact. And restoring everything publishes a meeting
twice when main still has the sidecar its batch is collected from.
"""

import hashlib
import json
import os
import shutil
import subprocess

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = "scripts/rescue_unpushed.sh"
DAY = "2026-05-14"
THREADS = "data/threads/%s.json" % DAY
SIDECAR = "data/pending-batches/%s.json" % DAY
MEMBERS = "data/members.json"
# In every piece of content that belongs to a commit someone removed.
REMOVED = "REMOVED-ON-PURPOSE"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "bot", "GIT_AUTHOR_EMAIL": "bot@example.com",
    "GIT_COMMITTER_NAME": "bot", "GIT_COMMITTER_EMAIL": "bot@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}
HUMAN = {"GIT_COMMITTER_NAME": "h", "GIT_COMMITTER_EMAIL": "human@example.com"}


# ---------- the workflow ----------

def _steps():
    yaml = pytest.importorskip("yaml")
    path = os.path.join(REPO_ROOT, ".github", "workflows", "daily-batch.yml")
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh.read())["jobs"]["fetch-and-summarize"]["steps"]


def _step(step_id):
    return next((s for s in _steps() if s.get("id") == step_id), None)


def _push_tail():
    run = _step("commit")["run"]
    return run[run.index("if ! AHEAD="):]


# ---------- scratch repos ----------

def _git(repo, *args, env=None):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV, **(env or {})}).stdout.strip()


def _tid(meeting, index=0, day=DAY):
    digest = hashlib.sha256(meeting.encode("utf-8")).hexdigest()[:6]
    return "t_%s_%s_%02d" % (day.replace("-", ""), digest, index)


def _thread(meeting, index=0, text="body", member="m_old", related=()):
    return {"id": _tid(meeting, index), "topic": text,
            "speeches": [{"memberId": member, "quote": text}],
            "relatedThreads": [{"threadId": i, "topic": t} for i, t in related]}


def _sidecar(meeting, batches=("b1",)):
    return {"schema_version": 4, "date": DAY,
            "attempts": [{"batch_id": b} for b in batches],
            "meetings": [{"meeting_id": meeting, "threads": []}]}


def _write(repo, path, value):
    target = repo / path
    if value is None:
        target.unlink()
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(value if isinstance(value, str)
                      else json.dumps(value, ensure_ascii=False, indent=2),
                      encoding="utf-8")


def _read(repo, path):
    return json.loads((repo / path).read_text(encoding="utf-8"))


def _commit(repo, subject, changes, env=None):
    for path, value in changes.items():
        _write(repo, path, value)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject, env=env)
    return _git(repo, "rev-parse", "HEAD")


class Run:
    """remote main = base - removed; `ours` is the runner, checked out there."""

    def __init__(self, tmp_path, removed=None):
        if shutil.which("git") is None:
            pytest.skip("git is not installed")
        self.tmp = tmp_path
        self.remote = tmp_path / "remote.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.remote))
        seed = tmp_path / "seed"
        _git(tmp_path, "init", "-q", "-b", "main", str(seed))
        for path in (SCRIPT, "scripts/pipeline/jsonio.py"):
            (seed / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(os.path.join(REPO_ROOT, path), seed / path)
        self.base = _commit(seed, "base", {
            THREADS: [_thread("published")],
            MEMBERS: {"m_old": {"id": "m_old", "name": "Old"}}})
        self.start = _commit(seed, "removed", removed or {
            "data/removed.json": [REMOVED]})
        _git(seed, "push", "-q", str(self.remote), "HEAD:main")
        # Shallow, like the workflow's checkout.
        self.ours = self._clone("ours")

    def _clone(self, name):
        target = self.tmp / name
        _git(self.tmp, "clone", "-q", "--depth", "60", "file://%s" % self.remote, str(target))
        return target

    def push(self):
        _git(self.ours, "push", "-q", "origin", "HEAD:main")

    def reset_remote(self, oid):
        _git(self.remote, "update-ref", "refs/heads/main", oid)

    def _bash(self, run, **env):
        return subprocess.run(
            ["bash", "-e", "-c", run], cwd=str(self.ours), capture_output=True,
            text=True, timeout=120,
            env=dict(os.environ, GITHUB_REF_NAME="main", RUN_START_OID=self.start,
                     **{**GIT_ENV, **env}))

    def stop(self):
        """Run the real push tail; it must refuse."""
        proc = self._bash(_push_tail())
        assert proc.returncode != 0, "the push went through: " + proc.stdout
        assert "LOCAL" in proc.stdout
        return proc

    def rescue(self, **env):
        """Run the workflow's rescue step; returns (proc, saved dir, outputs)."""
        runner_temp = self.tmp / "runner-temp"
        runner_temp.mkdir(exist_ok=True)
        output = self.tmp / "github-output"
        output.write_text("", encoding="utf-8")
        step = _step("rescue")
        assert step, "the workflow has no rescue step: the commits die with the runner"
        proc = self._bash(step["run"], RUNNER_TEMP=str(runner_temp),
                          GITHUB_OUTPUT=str(output), **env)
        return proc, runner_temp / "unpushed-commits", output.read_text(encoding="utf-8")

    def restore(self, saved, name="restored"):
        """What CLAUDE.md tells a human to do, with the runner gone."""
        shutil.rmtree(self.ours, ignore_errors=True)
        clone = self.tmp / name
        if not clone.exists():
            self._clone(name)
        return clone, _apply(clone, saved)


def _apply(clone, saved):
    return subprocess.run(["bash", SCRIPT, "apply", str(saved)], cwd=str(clone),
                          capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, **GIT_ENV))


def _ok(proc):
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


def _files(saved):
    return {p.relative_to(saved).as_posix(): p.read_text(encoding="utf-8")
            for p in saved.rglob("*") if p.is_file()}


def _ids(repo):
    return [t["id"] for t in _read(repo, THREADS)]


# ---------- what comes back ----------

def test_a_stopped_run_is_restored_from_the_saved_files_alone(tmp_path):
    """The issue. The remote was reset past a commit; this run holds an
    unpushed sidecar and the day's threads. Both come back, and nothing of the
    removed commit does — including through a thread's related links."""
    other_day = "data/pending-batches/2026-05-15.json"
    run = Run(tmp_path, removed={
        THREADS: [_thread("published"), _thread("gone", text=REMOVED)],
        MEMBERS: {"m_old": {"id": "m_old", "name": "Old"},
                  "m_start": {"id": "m_start", "name": "Start"}}})
    _commit(run.ours, "chore(pipeline): persist pending batch", {
        other_day: _sidecar("in-flight")})
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("gone", text=REMOVED),
                  _thread("new", 0, member="m_new",
                          related=[(_tid("gone"), REMOVED), (_tid("new", 1), "sibling")]),
                  _thread("new", 1, member="m_start")],
        MEMBERS: {"m_old": {"id": "m_old", "name": "Old"},
                  "m_start": {"id": "m_start", "name": "Start"},
                  "m_new": {"id": "m_new", "name": "New"}}})
    run.reset_remote(run.base)
    run.stop()

    proc, saved, outputs = run.rescue()
    _ok(proc)
    assert "saved=true" in outputs
    assert "data: daily-batch run" in (saved / "MANIFEST.txt").read_text(encoding="utf-8")
    for name, text in _files(saved).items():
        assert REMOVED not in text, "%s carries the removed commit" % name

    clone, proc = run.restore(saved)
    _ok(proc)
    assert _ids(clone) == [_tid("published"), _tid("new", 0), _tid("new", 1)]
    assert _read(clone, other_day) == _sidecar("in-flight")
    # A speech has only a memberId; without these the site shows the raw id.
    # m_start was registered by the removed commit, not by this run.
    members = _read(clone, MEMBERS)
    assert (members["m_new"]["name"], members["m_start"]["name"]) == ("New", "Start")
    links = _read(clone, THREADS)[1]["relatedThreads"]
    assert [link["threadId"] for link in links] == [_tid("new", 1)]

    before = _files(clone / "data")
    assert "Nothing to add." in _ok(_apply(clone, saved)).stdout
    assert _files(clone / "data") == before, "applying twice changed something"


def test_a_sidecar_that_was_pushed_and_then_removed_is_saved(tmp_path):
    """The early push landed, so the sidecar is not in origin/main..HEAD; the
    reset then took it off the remote. Its batch id exists nowhere else."""
    run = Run(tmp_path)
    _commit(run.ours, "chore(pipeline): persist pending batch", {SIDECAR: _sidecar("M")})
    run.push()
    _commit(run.ours, "data: daily-batch run", {"data/status.json": {}})
    run.reset_remote(run.base)
    run.stop()
    _, saved, _ = run.rescue()
    clone, proc = run.restore(saved)
    _ok(proc)
    assert _read(clone, SIDECAR) == _sidecar("M")


def test_a_collected_batch_comes_back_as_threads_not_as_a_sidecar(tmp_path):
    """The run collected a sidecar an earlier run left. Its results are in the
    threads; restoring the sidecar too would publish them a second time."""
    run = Run(tmp_path, removed={SIDECAR: _sidecar("M")})
    _commit(run.ours, "data: daily-batch run", {
        SIDECAR: None, THREADS: [_thread("published"), _thread("M")]})
    run.reset_remote(run.base)
    run.stop()
    _, saved, _ = run.rescue()
    clone, proc = run.restore(saved)
    _ok(proc)
    assert _ids(clone) == [_tid("published"), _tid("M")]
    assert not (clone / SIDECAR).exists()


def _collect_m1(clone, fake_client):
    """The next run's Collect, for real, with meeting M1's batch finished."""
    import summarize
    from tests.conftest import _ResultEntry
    from tests.test_resume import _meeting

    _write(clone, "raw/ndl-%s.json" % DAY, {"meetings": [_meeting()]})
    batches = fake_client.messages.batches
    batches.statuses["b1"] = "ended"
    batches.results_by_id["b1"] = [_ResultEntry("s_abc_00", "succeeded", text=json.dumps(
        {"speeches": [{"speechOrder": 1, "tension": "確認", "summaries":
                       {"easy": "e", "teen": "t", "adult": "a"}}], "commitments": []}))]
    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x", raw_dir=str(clone / "raw"),
        pending_dir=str(clone / "data/pending-batches"),
        threads_dir=str(clone / "data/threads"),
        budget_seconds=0, poll_seconds=0, ci_commit=False)


def test_a_meeting_main_will_collect_itself_is_not_added(tmp_path, fake_client):
    """Early push landed, only the last push failed: main has the sidecar and
    the next Collect appends its threads without looking at ids. Run the real
    Collect after the restore — the meeting must be there once."""
    from tests.test_resume import _correct_hash, _sidecar_with_one_thread

    sidecar = _sidecar_with_one_thread(_correct_hash())
    run = Run(tmp_path)
    _commit(run.ours, "chore(pipeline): persist pending batch", {SIDECAR: sidecar})
    run.push()
    _commit(run.ours, "data: daily-batch run", {
        SIDECAR: None, THREADS: [_thread("published"), _thread("M1")]})
    _, saved, _ = run.rescue()
    clone, proc = run.restore(saved)
    _ok(proc)
    assert "still holds" in proc.stdout
    assert _ids(clone) == [_tid("published")]

    _collect_m1(clone, fake_client)
    hashes = [i.split("_")[2] for i in _ids(clone)]
    assert sorted(hashes) == sorted(i.split("_")[2] for i in (_tid("published"), _tid("M1")))


def test_a_half_published_batch_comes_back_without_the_published_half(
        tmp_path, fake_client):
    """Meeting P of the batch is already on main, M1 is not. Skipping the whole
    sidecar would lose M1's paid result; restoring it whole would publish P
    twice. The real Collect must accept what is left."""
    from tests.test_resume import _correct_hash, _sidecar_with_one_thread

    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"].insert(0, {"meeting_id": "P", "outcome": {}, "threads": []})
    run = Run(tmp_path)
    _commit(run.ours, "chore(pipeline): persist pending batch", {SIDECAR: sidecar})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    _write(clone, THREADS, [_thread("P")])
    _, proc = run.restore(saved, "later")
    _ok(proc)
    assert [m["meeting_id"] for m in _read(clone, SIDECAR)["meetings"]] == ["M1"]
    assert "Nothing to add." in _ok(_apply(clone, saved)).stdout
    _collect_m1(clone, fake_client)
    assert [i.split("_")[2] for i in _ids(clone)] == [
        _tid("P").split("_")[2], _tid("M1").split("_")[2]]


@pytest.mark.parametrize("also_there, safe", [((), True), (("X",), False)])
def test_the_operator_is_told_whether_the_pending_batch_can_go(
        tmp_path, also_there, safe):
    """CLAUDE.md has a person remove a sidecar whose batch never arrives. If it
    also holds a meeting this artifact lacks, that loses a paid result."""
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M")]})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    pending = _sidecar("M")
    pending["meetings"] += [{"meeting_id": m, "threads": []} for m in also_there]
    _write(clone, SIDECAR, pending)
    _, proc = run.restore(saved, "later")
    _ok(proc)
    assert ("every meeting it holds is in this artifact" in proc.stdout) == safe
    assert ("do NOT remove it: it also holds X" in proc.stdout) == (not safe)


def test_a_meeting_already_republished_is_not_added_again(tmp_path):
    """The next run got there first and numbered its threads differently, so
    comparing whole ids would publish the meeting twice."""
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M", 0), _thread("N", 0)]})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    _write(clone, THREADS, [_thread("published"), _thread("M", 7)])
    _, proc = run.restore(saved, "later")
    _ok(proc)
    assert _ids(clone) == [_tid("published"), _tid("M", 7), _tid("N", 0)]


@pytest.mark.parametrize("there, published, expected", [
    (("b1",), False, ["b1", "b2"]),           # this run resubmitted what is there
    (("b1", "b3"), False, ["b1", "b3"]),      # a later run resubmitted it as well
    (("b1",), True, ["b1"]),                  # its meeting is already published
])
def test_a_resubmitted_batch_replaces_only_the_one_it_continues(
        tmp_path, there, published, expected):
    run = Run(tmp_path)
    _commit(run.ours, "chore(pipeline): persist pending batch", {
        SIDECAR: _sidecar("M", ("b1", "b2"))})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    _write(clone, SIDECAR, _sidecar("M", there))
    if published:
        _write(clone, THREADS, [_thread("M")])
    _, proc = run.restore(saved, "later")
    _ok(proc)
    assert [a["batch_id"] for a in _read(clone, SIDECAR)["attempts"]] == expected


# ---------- what must not be saved ----------

def test_another_persons_commit_taken_in_by_a_rebase_is_not_saved(tmp_path):
    run = Run(tmp_path)
    _commit(run.ours, "theirs", {
        THREADS: [_thread("published"), _thread("theirs", text=REMOVED)]}, env=HUMAN)
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("theirs", text=REMOVED), _thread("M")]})
    proc, saved, _ = run.rescue()
    _ok(proc)
    files = _files(saved)
    assert [t["id"] for t in json.loads(files["threads/%s.json" % DAY])] == [_tid("M")]
    assert not any(REMOVED in text for text in files.values())


def test_no_credential_and_no_unexpected_file_is_saved(tmp_path):
    """The artifact is public. checkout keeps its token in .git/config or under
    RUNNER_TEMP; the working tree may hold files #75 refused to commit."""
    token = "x-access-token-FAKE"
    run = Run(tmp_path)
    _commit(run.ours, "chore(pipeline): persist pending batch", {
        "data/pending-batches/2026-05-15.json": _sidecar("P")})
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M")]})
    _git(run.ours, "config", "http.extraheader", token)
    _write(run.ours, "data/threads/2026-05-13.json", token)
    (tmp_path / "runner-temp").mkdir()
    (tmp_path / "runner-temp" / "credentials").write_text(token, encoding="utf-8")
    proc, saved, _ = run.rescue(ANTHROPIC_API_KEY=token)
    _ok(proc)
    files = _files(saved)
    assert set(files) == {"MANIFEST.txt", "members.json", "threads/%s.json" % DAY,
                          "sidecars/2026-05-15.json"}
    assert not any(token in text for text in files.values())
    assert token not in proc.stdout + proc.stderr


# ---------- when saving itself is in trouble ----------

def test_a_rebase_left_part_way_does_not_hide_the_days_commit(tmp_path):
    """HEAD sits on an intermediate commit then; the branch does not."""
    run = Run(tmp_path)
    middle = _commit(run.ours, "chore(pipeline): persist pending batch", {
        "data/pending-batches/2026-05-15.json": _sidecar("P")})
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M")]})
    _git(run.ours, "checkout", "-q", "--detach", middle)
    _, saved, _ = run.rescue()
    assert "threads/%s.json" % DAY in _files(saved)


@pytest.mark.parametrize("start", ["", "0" * 40])
def test_without_a_starting_point_nothing_is_saved(tmp_path, start):
    """Falling back to origin/main would pull removed commits into the range."""
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M")]})
    run.start = start
    proc, saved, outputs = run.rescue()
    assert proc.returncode != 0
    assert not saved.exists()
    assert "saved=" not in outputs
    # The reader must not take this for the reason the day was lost.
    assert "SECOND failure" in proc.stdout


def test_nothing_committed_is_said_and_uploads_nothing(tmp_path):
    proc, saved, outputs = Run(tmp_path).rescue()
    _ok(proc)
    assert not saved.exists()
    assert outputs == ""
    assert "NOT saved" in proc.stdout


def test_one_unreadable_file_does_not_cost_the_others(tmp_path):
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        "data/threads/2026-05-13.json": '[{"id": ',
        THREADS: [_thread("published"), _thread("M")]})
    proc, saved, outputs = run.rescue()
    assert proc.returncode != 0
    assert "saved=true" in outputs
    files = _files(saved)
    assert "threads/%s.json" % DAY in files
    assert "data/threads/2026-05-13.json" in files["MANIFEST.txt"]


@pytest.mark.parametrize("path", [THREADS, SIDECAR])
@pytest.mark.parametrize("body", ["{", '{"meetings": [{}], "attempts": []}'])
def test_an_unreadable_file_on_main_costs_only_its_own_date(tmp_path, path, body):
    """Neither damaged JSON nor a manifest with a missing key may stop the
    other dates, and the operator has to be told which file it was."""
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        "data/threads/2026-05-13.json": [_thread("first")],
        THREADS: [_thread("published"), _thread("M")]})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    _write(clone, path, body)
    before = (clone / THREADS).read_text(encoding="utf-8")
    _, proc = run.restore(saved, "later")
    assert proc.returncode != 0
    assert path in proc.stdout
    assert (clone / "data/threads/2026-05-13.json").exists()
    assert (clone / THREADS).read_text(encoding="utf-8") == before


def test_a_damaged_saved_sidecar_costs_only_itself(tmp_path):
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        "data/pending-batches/2026-05-15.json": {
            "attempts": [{"batch_id": "b1"}], "meetings": [{}]},
        THREADS: [_thread("published"), _thread("M")]})
    _, saved, _ = run.rescue()
    clone, proc = run.restore(saved)
    assert proc.returncode != 0
    assert "2026-05-15.json" in proc.stdout
    assert _ids(clone) == [_tid("published"), _tid("M")]


def test_a_sidecar_the_run_only_marked_is_not_saved(tmp_path):
    """Collect also commits a sidecar just to mark it held. Nothing new was
    paid for, and its content is whatever the removed commit put there."""
    run = Run(tmp_path, removed={SIDECAR: _sidecar(REMOVED)})
    _commit(run.ours, "chore(pipeline): persist pending batch", {
        SIDECAR: dict(_sidecar(REMOVED), blocked={"reason": "hash_mismatch"})})
    _commit(run.ours, "data: daily-batch run", {
        "data/threads/2026-05-13.json": [_thread("M")]})
    proc, saved, _ = run.rescue()
    _ok(proc)
    assert not any(REMOVED in text for text in _files(saved).values())


def test_an_interrupted_restore_does_not_lose_the_speakers(tmp_path):
    """A second apply skips the threads the first one wrote, so whatever it had
    not written yet must not be the only copy of their speakers' names."""
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M", member="m_new")],
        MEMBERS: {"m_old": {"id": "m_old", "name": "Old"},
                  "m_new": {"id": "m_new", "name": "New"}}})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    jsonio = clone / "scripts/pipeline/jsonio.py"
    real = jsonio.read_text(encoding="utf-8")
    jsonio.write_text(real + """
_write, _calls = write_json_atomic, []
def write_json_atomic(*args, **kwargs):
    if _calls:
        raise KeyboardInterrupt
    _calls.append(1)
    _write(*args, **kwargs)
""", encoding="utf-8")
    _, proc = run.restore(saved, "later")
    assert proc.returncode != 0
    jsonio.write_text(real, encoding="utf-8")
    _ok(_apply(clone, saved))
    assert _tid("M") in _ids(clone)
    assert _read(clone, MEMBERS)["m_new"]["name"] == "New"


def test_a_meeting_saved_both_ways_comes_back_once(tmp_path):
    """Collect would append the sidecar's results to the restored threads."""
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        SIDECAR: _sidecar("M"), THREADS: [_thread("published"), _thread("M")]})
    _, saved, _ = run.rescue()
    clone, proc = run.restore(saved)
    _ok(proc)
    assert _tid("M") in _ids(clone)
    assert not (clone / SIDECAR).exists()


def test_a_link_to_a_skipped_thread_is_dropped(tmp_path):
    run = Run(tmp_path)
    _commit(run.ours, "data: daily-batch run", {
        THREADS: [_thread("published"), _thread("M"),
                  _thread("N", related=[(_tid("M"), "M")])]})
    _, saved, _ = run.rescue()
    clone = run._clone("later")
    _write(clone, THREADS, [_thread("published"), _thread("M", 7)])
    _, proc = run.restore(saved, "later")
    _ok(proc)
    assert _read(clone, THREADS)[-1]["relatedThreads"] == []


# ---------- the wiring ----------

@pytest.mark.parametrize("outcome, incomplete", [("success", False), ("failure", True)])
def test_a_partial_save_is_announced_as_partial(tmp_path, outcome, incomplete):
    """What was written before a failure is uploaded too, so a green upload
    alone does not mean everything is in it."""
    point = next(s for s in _steps() if s.get("name") == "Point at the saved commits")
    assert point["env"].get("RESCUE") == "${{ steps.rescue.outcome }}"
    summary = tmp_path / "summary"
    proc = _ok(subprocess.run(
        ["bash", "-e", "-c", point["run"]], capture_output=True, text=True, timeout=30,
        env=dict(os.environ, ARTIFACT="the-artifact", RESCUE=outcome,
                 GITHUB_STEP_SUMMARY=str(summary))))
    for text in (proc.stdout, summary.read_text(encoding="utf-8")):
        assert "the-artifact" in text
        assert ("INCOMPLETE" in text) == incomplete



def test_the_steps_run_after_a_failed_commit_step():
    steps = _steps()
    commit = next(i for i, s in enumerate(steps) if s.get("id") == "commit")
    rescue, upload, point = steps[commit + 1:commit + 4]
    assert rescue["id"] == "rescue"
    # Without a status function the condition gets an implicit success() and
    # never runs on the one path it exists for.
    assert rescue["if"] == ("${{ always() && (steps.commit.outcome == 'failure' || "
                            "steps.commit.outcome == 'cancelled') }}")
    assert upload["uses"] == "actions/upload-artifact@v7"
    assert upload["if"] == "${{ always() && steps.rescue.outputs.saved == 'true' }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/unpushed-commits/"
    assert upload["with"]["if-no-files-found"] == "error"
    assert "github.run_attempt" in upload["with"]["name"]
    # Nothing may say "saved" before the upload has succeeded.
    assert point["if"] == "${{ always() && steps.%s.outcome == 'success' }}" % upload["id"]
    assert point["env"]["ARTIFACT"] == upload["with"]["name"]
    for step in (rescue, upload, point):
        assert "continue-on-error" not in step
    assert " apply" not in rescue["run"], "restoring is a human's decision"


def test_the_operator_is_sent_to_a_section_that_exists():
    heading = "Restoring an unpushed daily-batch run"
    with open(os.path.join(REPO_ROOT, "CLAUDE.md"), encoding="utf-8") as fh:
        assert "### %s" % heading in fh.read()
    point = next(s for s in _steps() if s.get("name") == "Point at the saved commits")
    assert heading in point["run"]
    assert "dies with the runner" not in _step("commit")["run"]
