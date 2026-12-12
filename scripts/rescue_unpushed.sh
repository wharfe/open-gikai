#!/usr/bin/env bash
# Keep what a daily-batch run committed but could not push, and put it back (#149).
#
#   save <dir>    CI, right after a failed commit step: write <dir> from the
#                 commits this run made. Reads git only; never fetches or pushes.
#   apply <dir>   A human, on a branch cut from main: add what is missing to
#                 data/. Writes files only; never commits or pushes.
#
# The procedure, and what is deliberately not saved, is in CLAUDE.md under
# "Restoring an unpushed daily-batch run".
#
# Why not a bundle or patches: after a reset, origin/<branch>..HEAD needs the
# removed commit to apply, and a patch or a whole file carries that commit's
# content into an artifact anyone signed in to GitHub can download. So this
# saves only the threads whose ids THIS run added.
set -euo pipefail

if [ "$#" -ne 2 ] || { [ "$1" != save ] && [ "$1" != apply ]; }; then
  echo "usage: rescue_unpushed.sh save|apply <dir>" >&2
  exit 64
fi

exec python3 - "$1" "$2" <<'PY'
import hashlib
import json
import os
import re
import subprocess
import sys

THREADS = re.compile(r"^data/threads/(\d{4}-\d{2}-\d{2})\.json$")
SIDECARS = re.compile(r"^data/pending-batches/(\d{4}-\d{2}-\d{2})\.json$")
DATED = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$")
MEMBERS = "data/members.json"
# Damaged JSON, or JSON of another shape. Costs the file it is in, not the rest.
UNREADABLE = (ValueError, TypeError, KeyError, AttributeError)


def git(*args, check=True):
    proc = subprocess.run(["git", *args], stdout=subprocess.PIPE)
    if proc.returncode and not check:
        return None
    proc.check_returncode()
    return proc.stdout.decode("utf-8")


def parse(text, path, kind):
    value = json.loads(text)
    if not isinstance(value, kind):
        raise TypeError(f"{path}: top level is {type(value).__name__}")
    if kind is list and not all(isinstance(t, dict) and isinstance(t.get("id"), str)
                                for t in value):
        raise TypeError(f"{path}: an entry is not a thread")
    return value


def at(rev, path, kind):
    """The JSON at rev:path, or an empty one when the path is not there."""
    if not git("ls-tree", "--name-only", rev, "--", path).strip():
        return kind()
    return parse(git("show", f"{rev}:{path}"), path, kind)


def on_disk(path, kind):
    if not os.path.exists(path):
        return kind()
    with open(path, encoding="utf-8") as fh:
        return parse(fh.read(), path, kind)


def meeting_of(thread_id):
    # make_thread_id in summarize.py: t_<yyyymmdd>_<hash of meeting_id>_<nn>
    return thread_id.rsplit("_", 1)[0].rsplit("_", 1)[-1]


def meetings_in(sidecar):
    """{the hash a thread id carries: meeting id}"""
    return {hashlib.sha256(m["meeting_id"].encode("utf-8")).hexdigest()[:6]: m["meeting_id"]
            for m in sidecar["meetings"]}


def batch_ids(sidecar):
    return [a["batch_id"] for a in sidecar["attempts"]]


def save(out):
    branch = os.environ["GITHUB_REF_NAME"]
    start = os.environ.get("RUN_START_OID", "")
    # No fallback to origin/<branch>: after a reset it is OLDER than what this
    # run started from, and the removed commits would fall inside the range.
    if not start or git("cat-file", "-e", f"{start}^{{commit}}", check=False) is None:
        sys.exit("RUN_START_OID is not a commit in this checkout, so this run's own "
                 "commits cannot be told from others. Nothing was saved.")
    # The branch, not HEAD: a rebase whose abort failed leaves HEAD part-way.
    tip = (git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}",
               check=False) or git("rev-parse", "HEAD")).strip()
    # A retry's rebase also takes in other people's pushes; the committer is
    # what tells them apart from this run's commits.
    me = re.search(r"<(.*)>", git("var", "GIT_COMMITTER_IDENT")).group(1)
    own = []
    for line in git("log", "--reverse", "--no-merges", "--format=%H%x09%ce%x09%s",
                    tip, "--not", start).splitlines():
        oid, email, subject = line.split("\t", 2)
        if email == me:
            own.append((oid, subject))

    added, sidecar_dates, unreadable = {}, set(), []
    for oid, _ in own:
        for path in git("diff-tree", "-r", "--no-commit-id", "--name-only",
                        "--no-renames", oid).splitlines():
            try:
                if THREADS.match(path):
                    before = {t["id"] for t in at(f"{oid}^", path, list)}
                    after = {t["id"] for t in at(oid, path, list)}
                    added.setdefault(path, set()).update(after - before)
                elif SIDECARS.match(path):
                    sidecar_dates.add(path)
            except UNREADABLE as exc:
                unreadable.append(f"{path} at {oid}: {exc.__class__.__name__}")

    files = {}
    threads = {}
    for path, ids in sorted(added.items()):
        try:
            kept = [t for t in at(tip, path, list) if t["id"] in ids]
        except UNREADABLE as exc:
            unreadable.append(f"{path} at {tip}: {exc.__class__.__name__}")
            continue
        if kept:
            threads[THREADS.match(path).group(1)] = kept
    saved_ids = {t["id"] for kept in threads.values() for t in kept}
    speakers = set()
    for date, kept in threads.items():
        for t in kept:
            # A link carries the other thread's topic, which may belong to a
            # commit someone removed on purpose. Keep links among these only.
            if "relatedThreads" in t:
                t["relatedThreads"] = [r for r in t["relatedThreads"] or []
                                       if r.get("threadId") in saved_ids]
            speakers |= {s.get("memberId") for s in t.get("speeches") or []}
        files[f"threads/{date}.json"] = kept
    for path in sorted(sidecar_dates):
        try:
            sidecar = at(tip, path, dict)
            # Gone at the tip = its results are already in the threads above.
            # No new batch = Collect only marked it held: nothing was paid for,
            # and the content is from before this run.
            before = at(start, path, dict)
            submitted = sidecar and (set(batch_ids(sidecar))
                                     - set(batch_ids(before) if before else []))
        except UNREADABLE as exc:
            unreadable.append(f"{path} at {tip}: {exc.__class__.__name__}")
            continue
        if submitted:
            files[f"sidecars/{SIDECARS.match(path).group(1)}.json"] = sidecar
    if threads:
        # A speech carries only a memberId. Every speaker, not just the ones
        # this run registered: a removed commit may have registered the others,
        # and validate-data.mjs --fix would then publish the bare id as a name.
        try:
            files["members.json"] = {k: v for k, v in at(tip, MEMBERS, dict).items()
                                     if k in speakers}
        except UNREADABLE as exc:
            unreadable.append(f"{MEMBERS} at {tip}: {exc.__class__.__name__}")

    if not files and not unreadable:
        print("Nothing to save: no commit of this run holds new threads or a pending "
              "batch. Anything it had not committed yet is NOT saved.")
        return 0

    env = os.environ.get
    manifest = [
        f"run: {env('GITHUB_SERVER_URL', '')}/{env('GITHUB_REPOSITORY', '')}"
        f"/actions/runs/{env('GITHUB_RUN_ID', '')} attempt {env('GITHUB_RUN_ATTEMPT', '')}",
        f"started from: {start}",
        f"saved from: {tip}",
        'how to restore: CLAUDE.md, "Restoring an unpushed daily-batch run"',
        "", "commits of this run:", *(f"  {oid} {subject}" for oid, subject in own),
        "", "threads added:",
        *(f"  {date}: {' '.join(t['id'] for t in kept)}" for date, kept in threads.items()),
        "", "pending batches:",
        *(f"  {name[len('sidecars/'):-len('.json')]}" for name in files
          if name.startswith("sidecars/")),
        "", "could not be read, so not saved:", *(f"  {u}" for u in unreadable), "",
    ]
    os.makedirs(out)  # raises if it exists: never mix with another run's files
    output = env("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write("saved=true\n")
    with open(os.path.join(out, "MANIFEST.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(manifest))
    for name, value in files.items():
        path = os.path.join(out, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Plain write, not write_json_atomic: a new file in a directory that is
        # uploaded and never committed, and the checkout may predate that module.
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
    print("\n".join(manifest))
    if unreadable:
        sys.exit("Some files could not be read and are missing from what was saved "
                 "(listed above).")
    return 0


def apply(src):
    if not os.path.isfile(os.path.join(src, "MANIFEST.txt")):
        sys.exit(f"{src} has no MANIFEST.txt — not a saved run.")
    sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
    from pipeline.jsonio import write_json_atomic

    def dated(kind):
        folder = os.path.join(src, kind)
        names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        return [n for n in names if DATED.match(n)]

    # Everything is read and decided before anything is written. A file that
    # cannot be read costs its own date only: one damaged sidecar must not keep
    # every other date off the site.
    writes, report, failed = [], [], []

    def unreadable(what, name, exc):
        failed.append(name)
        report.append(f"NOT restored, {what} {name}: a file for that date cannot be read "
                      f"({exc.__class__.__name__}: {exc}). Look at data/threads/{name}, "
                      f"data/pending-batches/{name} and the saved copy.")

    restored, added_on = [], {}
    for name in dated("threads"):
        target = f"data/threads/{name}"
        try:
            current = on_disk(target, list)
            here = {meeting_of(t["id"]) for t in current}
            pending = on_disk(f"data/pending-batches/{name}", dict)
            queued = meetings_in(pending) if pending else {}
            saved = on_disk(os.path.join(src, "threads", name), list)
        except UNREADABLE as exc:
            unreadable("threads of", name, exc)
            continue
        new = []
        for t in saved:
            meeting = meeting_of(t["id"])
            if meeting in here:
                report.append(f"skipped {t['id']}: its meeting is already in {target}")
            elif meeting in queued:
                report.append(f"skipped {t['id']}: data/pending-batches/{name} still holds "
                              "its meeting. Check after the next run that it was "
                              "published; if not, see CLAUDE.md")
            else:
                new.append(t)
        restored += new
        added_on[name] = new
        waiting = {meeting_of(t["id"]) for t in saved} & set(queued)
        if waiting:
            elsewhere = [queued[m] for m in queued if m not in waiting]
            report.append(f"  data/pending-batches/{name}: " + (
                f"do NOT remove it: it also holds {', '.join(elsewhere)}, which this "
                "artifact does not have" if elsewhere
                else "every meeting it holds is in this artifact"))
        if new:
            writes.append((target, current + new))
            report.append(f"added {len(new)} thread(s) to {target}")
    for name in dated("sidecars"):
        target = f"data/pending-batches/{name}"
        try:
            saved = on_disk(os.path.join(src, "sidecars", name), dict)
            current = on_disk(target, dict)
            here = {meeting_of(t["id"]) for t in on_disk(f"data/threads/{name}", list)}
            # Including the threads restored above: a meeting saved both ways
            # would be published a second time when the sidecar is collected.
            here |= {meeting_of(t["id"]) for t in added_on.get(name, [])}
            # Collect and a resubmit both go by the manifest, so dropping a
            # published meeting from it keeps the others collectable.
            published = [i for m, i in meetings_in(saved).items() if m in here]
            saved["meetings"] = [m for m in saved["meetings"]
                                 if m["meeting_id"] not in published]
            ours, theirs = batch_ids(saved), batch_ids(current) if current else []
        except UNREADABLE as exc:
            unreadable("pending batch of", name, exc)
            continue
        if published:
            report.append(f"left out of {target}, already in data/threads/{name}: "
                          f"{', '.join(published)}")
        if not saved["meetings"]:
            report.append(f"skipped {target}: nothing is left to collect")
        elif current == saved:
            report.append(f"skipped {target}: already there")
        elif ours[:len(theirs)] != theirs:
            report.append(f"skipped {target}: a different batch is pending there; the saved "
                          "one is NOT restored")
        elif current and ours == theirs:
            report.append(f"skipped {target}: the same batch is pending there with other "
                          "details; compare the two by hand")
        else:
            # Absent, or this run resubmitted the batch that is pending there.
            writes.append((target, saved))
            report.append(f"{'replaced' if current else 'added'} {target}")
    restored_ids = {t["id"] for t in restored}
    for t in restored:
        # A link to a skipped thread would point at an id nothing publishes.
        if "relatedThreads" in t:
            t["relatedThreads"] = [link for link in t["relatedThreads"]
                                   if link["threadId"] in restored_ids]
    speakers = {s.get("memberId") for t in restored for s in t.get("speeches") or []}
    saved_members = on_disk(os.path.join(src, "members.json"), dict)
    members = on_disk(MEMBERS, dict)
    missing = {k: v for k, v in saved_members.items()
               if k in speakers and k not in members}
    if missing:
        # First: if this is interrupted, a second run skips the threads already
        # written and would no longer know whose names they need.
        writes.insert(0, (MEMBERS, {**members, **missing}))
        report.append(f"added {len(missing)} member(s) to {MEMBERS}")

    for path, value in writes:
        # Each matches how the pipeline itself writes that file.
        write_json_atomic(path, value,
                          trailing_newline=not path.startswith("data/pending-batches/"))
    print("\n".join(report + ([] if writes else ["Nothing to add."])))
    return 1 if failed else 0


command, directory = sys.argv[1:]
if command == "apply":
    sys.exit(apply(directory))
try:
    sys.exit(save(directory))
except (Exception, SystemExit) as exc:
    if isinstance(exc, SystemExit) and not exc.code:
        raise
    # An operator reads the last error first; this one is not the cause.
    print("::error::Saving the unpushed commits failed or was incomplete. This is a "
          f"SECOND failure; the first is in the Commit and push data step. ({exc})")
    raise
PY
