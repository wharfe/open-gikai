#!/usr/bin/env python3
"""Print a line per data file that must NOT be committed, and why (#75).

#57's option (b). The atomic writer (option (c)) stops this pipeline from
*creating* a corrupt data file; it does nothing about one that arrives by another
route — a hand edit, a bad merge, a failing disk. That gap matters because
``src/lib/data.ts`` is deliberately fatal on a corrupt file: commit one and the
next Vercel production build dies, taking the whole site's deploy with it, long
after the run that committed it went green.

So the rule this implements is: **a file we cannot read must not enter the
commit.** Leaving it unstaged keeps the repository's previous version of that
date — the site is a day stale for one date instead of failing to build at all.

**That last sentence is only true when the repository's version is itself
readable, and for the causes named above it usually is not.** A hand edit or a
bad merge reaches CI *already committed*, so the checkout starts from the corrupt
file: ``git add`` stages content identical to ``HEAD``, ``git reset`` unstages
nothing, and the production build stays broken no matter what this run does. That
is not a reason to drop the check — the case it does cover (a file this run
damaged, which the atomic writer makes unlikely rather than impossible) is real —
but it is a reason the report must not claim a rescue it did not perform. So every
line carries a **verdict** about the committed copy alongside the reason, and the
caller words each case differently:

``head_ok``
    ``HEAD`` holds a readable version. Unstaging restores it; the site is stale
    for that path and nothing else.
``head_broken``
    ``HEAD`` holds an unreadable version too. Unstaging changes nothing that
    matters: the repository already contains a file that fails the production
    build, and only a human commit fixes it.

    For a thread file the report also names the way back (#77): the newest
    first-parent commit whose copy passes the check, with the command that
    restores it — `` -- last verifying version: <sha12> (...). To restore: git
    checkout <sha> -- ':(literal)<path>'`` appended to the reason field. It is a pointer,
    not an action: nothing is written, and a human decides, because only they
    know whether the broken edit was an intended one (a withdrawn thread) and
    whether the merge's first parent is really the mainline. With no such
    version in history (within the checkout's depth) the reason is unchanged.

``not_in_head``
    The file is new. Unstaging keeps it out entirely, so that date does not
    appear on the site — absent, not stale.
``head_unknown``
    The committed copy could not be inspected (no git, no ``HEAD``, unreadable
    object). Fails closed to *promise nothing*, because the alternative is
    telling an operator the site is fine when it may not be.

Reports through stdout, exits 0 unless it was misused. Same contract as
``check_stuck_batches.py`` and for the same reason: the caller runs several of
these in one step and needs to keep going, and a non-zero exit under ``set -e``
would abort the commit step — turning "one path is stale" into "nothing
publishes", which is the amplification #52/#65/#72 keep removing.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shlex
import subprocess
import sys

# Every path the daily commit stages, and the shape each must have. The frontend
# and the MCP bundle both index these, so the shape is not decoration: a thread
# file that parses to `{}` does not raise in `loadThreads` — it is skipped, and
# the date silently serves zero threads under a green build.
#
# `.progress.json` is deliberately absent: it is resume bookkeeping that lives in
# the same directory, is gitignored, and is not staged.
#
# Only ONE of these four is reachable for a syntax error today, and knowing which
# is the difference between a fence and a decoration:
#
# * `data/threads/*.json` — reachable. Every reader before the commit step is
#   guarded (validate-data.mjs, generate-feeds.js, generate-sitemap.mjs all
#   try/catch per file; gen_status.py dies but `--fix` swallows it as a non-fatal
#   error; the metrics step counts an unreadable file as 0 by design, #74).
# * `data/members.json` — the two failure modes are no longer symmetric, and
#   that changed under Gate3 on 2026-09-05 (see
#   docs/design-debate/member-links-rewiring/verdict.md §3 for the reversal
#   this paragraph now reflects). A *parse* failure still never gets here:
#   the Collect step reads members first and exits 1 by design
#   (`MembersUnreadable`), and if that is skipped, `validate-data.mjs`'s
#   `checkMembers` (a bare `JSON.parse`, scripts/validate-data.mjs:99) throws
#   on it too, with no `continue-on-error`. Either way the job is dead before
#   this step exists — that entry is dormant against a syntax error, same as
#   before.
#   The wrong-*shape* case ([] instead of an object) is now different from
#   what it was: `checkMembers` still does not die on it (`JSON.parse("[]")`
#   succeeds, and the member-lookup loop below it,
#   scripts/validate-data.mjs:100-118, just misreports rather than
#   throwing), but `enrich-members.mjs` no longer dies on it either — it
#   writes an `::error::` annotation, leaves the file untouched, and exits 0
#   (verified: `echo '[]' > x.json && node scripts/enrich-members.mjs
#   --members-path x.json` → annotation printed, exit 0, `x.json` unchanged),
#   because a non-object `data/members.json` means the file was already
#   broken in HEAD — a hand edit or a bad merge — and aborting the step under
#   `bash -e` a few steps before `git add data/members.json` would only throw
#   away that morning's already-assembled threads without fixing anything.
#   `generate-feeds.js` / `generate-sitemap.mjs` tolerate the same shape too
#   (bare `Object.keys`/`Object.entries` on an array just enumerate nothing).
#   So a wrong-shape `data/members.json` now survives every step ahead of
#   this one and DOES reach this checker — the `("data/members.json", dict)`
#   entry is live for that case, not dormant: it is what stops such a file
#   from being (re-)staged, and reports `head_broken` for exactly the case
#   that produces it (the shape already sat in HEAD). It remains dormant only
#   against the syntax-error case above, for the reason given there.
# * `data/status.json` — regenerated by gen_status.py under `--fix` before the
#   commit, so a corrupt one is normally overwritten rather than excluded. The
#   check covers the case where that regeneration itself failed.
# * `data/pending-batches/*.json` — a corrupt sidecar aborts the Collect step
#   first: `batch_state.load_sidecar` catches only `FileNotFoundError`. And a
#   sidecar this run wrote is already committed (and normally pushed) by
#   summarize.py's own `_git_commit_sidecar`, so excluding it here cannot
#   reach it either.
#
# The unreachable ones are kept rather than removed: they cost nothing, and the
# reason they are unreachable is a separate amplification (a corrupt file
# killing the morning outright) that is tracked on its own — not a property of
# this file. `data/status.json` and `data/pending-batches/*.json` still see
# `HEAD`-side corruption even though a run-introduced one is caught upstream.
# `data/members.json` is the odd one out in the other direction as of
# 2026-09-05: its *syntax-error* case is dormant against both (detailed
# above), but its *wrong-shape* case is now live and reachable — see above.
# Do not read any entry's mere presence as a claim of protection; read the
# paragraph for that path.
CHECKS = (
    ("data/threads/*.json", list),
    ("data/members.json", dict),
    ("data/status.json", dict),
    ("data/pending-batches/*.json", dict),
)

# #77: the patterns whose head_broken report names the last version in history
# that passes the check, and the command that restores it. Thread files only: a
# pending-batch sidecar is batch STATE (an older copy names an older batch, and
# pointing someone at it invites a rollback Collect would act on), and
# members.json / status.json are enriched or regenerated by the run itself.
#
# Suggested, never applied. An automatic restore was built and reviewed first
# and dropped, because each way it could go wrong is worse than the red it
# replaces — the site keeps serving its last good deploy while the build fails
# (#102), so the cost of NOT restoring is one stale date and a red run:
# * a human fixing the same file while the run is in flight turns the restore
#   into a rebase conflict at push time, and that loses the whole morning's
#   data commit (#82's shape) — checking the remote first narrows the window
#   but cannot close it without changing the workflow;
# * a broken *hand edit* is often an intended one (a withdrawn thread), and
#   restoring the version before it republishes what was withdrawn;
# * after a human `git pull` merge the first parent is the human's local side,
#   so "the newest good version on this branch" may never have been served.
SUGGESTABLE = ("data/threads/*.json",)

# How many first-parent commits that touched the file to look back through. The
# daily checkout is `fetch-depth: 60`, which bounds the search far more tightly;
# this only keeps a deep local clone from walking years of history.
RESTORE_SEARCH_LIMIT = 200

HEAD_OK = "head_ok"
HEAD_BROKEN = "head_broken"
NOT_IN_HEAD = "not_in_head"
HEAD_UNKNOWN = "head_unknown"


def _is_progress_file(path: str) -> bool:
    return path.endswith(".progress.json")


def _problem_with(text: str, expected: type) -> str | None:
    """Why this content cannot be committed, or ``None`` if it is fine.

    One function for both sides of the comparison on purpose: a verdict about the
    committed copy is only meaningful if it was judged by the same rule as the
    working-tree copy. Two rules would let a file be "broken" here and "fine"
    there for no reason an operator could follow.
    """
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        # RecursionError: deeply nested input. Uncaught, it would crash the
        # whole checker, and the caller then excludes NOTHING (it treats a
        # non-zero exit as "the check broke" and stages everything).
        return f"{exc.__class__.__name__}: {exc}"
    if not isinstance(data, expected):
        return (f"expected a JSON {expected.__name__}, found "
                f"{type(data).__name__}")
    return None


def _git(args: list, repo_root: str) -> subprocess.CompletedProcess | None:
    """``git -C repo_root <args>``, or ``None`` if git could not be run at all."""
    try:
        # --literal-pathspecs: every path here is a real file name, and a name
        # holding `*` or `[` must not match its neighbours as a pattern.
        return subprocess.run(["git", "-C", repo_root, "--literal-pathspecs"]
                              + args,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None


def committed_verdict(rel: str, expected: type, repo_root: str = ".") -> str:
    """What the repository's own copy of ``rel`` is — one of the four verdicts.

    Every branch that cannot *establish* an answer returns ``head_unknown``
    rather than guessing. Guessing ``not_in_head`` would report "that date is
    simply absent" for a file whose committed copy is breaking the build, which
    is the one wrong answer that reads as reassuring.
    """
    head = _git(["rev-parse", "--verify", "--quiet", "HEAD"], repo_root)
    if head is None or head.returncode != 0:
        return HEAD_UNKNOWN

    listed = _git(["ls-tree", "HEAD", "--", rel], repo_root)
    if listed is None or listed.returncode != 0:
        return HEAD_UNKNOWN
    if not listed.stdout.strip():
        return NOT_IN_HEAD

    blob = _git(["cat-file", "blob", f"HEAD:{rel}"], repo_root)
    if blob is None or blob.returncode != 0:
        return HEAD_UNKNOWN
    try:
        text = blob.stdout.decode("utf-8")
    except UnicodeDecodeError:
        return HEAD_BROKEN
    return HEAD_OK if _problem_with(text, expected) is None else HEAD_BROKEN


def _restorable(text: str, expected: type) -> bool:
    """Whether a historical copy is good enough to put back.

    ``_problem_with`` first — the rule the working copy and ``HEAD`` were judged
    by — and for a list file, additionally a list of objects only: the Python
    readers reject anything else (``_as_list_of_dicts``), and pointing a human
    at a version is a claim that it is *usable*, not merely that it parses.
    Stricter than the verdict on purpose: the verdict decides what to report,
    this decides what we recommend putting back.
    """
    if _problem_with(text, expected) is not None:
        return False
    if expected is list:
        return all(isinstance(item, dict) for item in json.loads(text))
    return True


def last_verifying_version(rel: str, expected: type,
                           repo_root: str = ".") -> tuple | None:
    """``(sha, blob_bytes)`` of the newest first-parent commit whose copy of
    ``rel`` is ``_restorable``, or ``None`` if none can be established.

    ``--first-parent``: only versions that actually stood on this branch are
    candidates. A plain ``rev-list`` also walks the side of a merge, ordered by
    commit date, so a bad merge could otherwise restore a branch's copy that the
    site never served.

    Walks newest-first and **stops** at the first candidate it cannot read, and
    at a commit where the path is absent: that is a deletion, the strongest form
    of withdrawal, and the copy from before it is exactly what must not be
    pointed at. Any failure means the newer version is unknown, and stepping
    past it could name something older than the last good one.
    ``None`` makes the caller report ``head_broken`` with no suggestion.
    """
    listed = _git(["rev-list", "--first-parent",
                   f"--max-count={RESTORE_SEARCH_LIMIT}", "HEAD", "--", rel],
                  repo_root)
    if listed is None or listed.returncode != 0:
        return None
    # The first entry is the newest commit that touched the path: HEAD's own
    # (broken) copy, or one HEAD inherited unchanged. It fails the check below
    # and costs one read.
    for sha in listed.stdout.decode("ascii", "replace").split():
        present = _git(["ls-tree", sha, "--", rel], repo_root)
        if present is None or present.returncode != 0:
            return None
        if not present.stdout.strip():
            return None  # deleted here: do not reach behind a withdrawal
        blob = _git(["cat-file", "blob", f"{sha}:{rel}"], repo_root)
        if blob is None or blob.returncode != 0:
            return None
        try:
            text = blob.stdout.decode("utf-8")
        except UnicodeDecodeError:
            continue  # read fine, content is broken: an older one may not be
        if _restorable(text, expected):
            return sha, blob.stdout
    return None


def _commit_summary(sha: str, repo_root: str) -> str:
    shown = _git(["log", "-1", "--format=%cs %s", sha], repo_root)
    if shown is None or shown.returncode != 0:
        return ""
    # One line, no tabs: this lands in the report's last field, and the caller
    # reads the line with `read -r f verdict why`.
    return " ".join(shown.stdout.decode("utf-8", "replace").split())


def restore_suggestion(rel: str, expected: type, repo_root: str = ".") -> str:
    """Text naming the last verifying version of ``rel`` and how to restore it,
    or ``""`` when history has none that can be established."""
    found = last_verifying_version(rel, expected, repo_root)
    if found is None:
        return ""
    sha, data = found
    count = len(json.loads(data.decode("utf-8")))
    # ASCII only: this is the first non-exception text the checker prints, and
    # a non-UTF-8 stdout must not turn a pointer into a crash (see main).
    summary = _commit_summary(sha, repo_root).encode(
        "ascii", "backslashreplace").decode("ascii")
    empty = (" -- an EMPTY version: restoring it leaves this date with 0 "
             "threads" if count == 0 else "")
    return (f" -- last verifying version: {sha[:12]} "
            f"({summary + ', ' if summary else ''}{count} entries{empty}; newest "
            f"first-parent commit that passes, so check it is the mainline copy "
            f"and that the broken edit was not an intended one). To restore: "
            f"git checkout {sha} -- {shlex.quote(':(literal)' + rel)}")


def problems_for(pattern: str, expected: type, repo_root: str = ".") -> list:
    """``(path, verdict, message)`` per file matching ``pattern`` we cannot commit.

    For a ``SUGGESTABLE`` pattern, a ``head_broken`` message also names the
    last verifying version in history and the command that restores it (#77).
    """
    suggest = pattern in SUGGESTABLE
    found = []
    for path in sorted(glob.glob(os.path.join(repo_root, pattern))):
        if _is_progress_file(path):
            continue
        rel = os.path.relpath(path, repo_root)
        try:
            with open(path, "r", encoding="utf-8") as f:
                why = _problem_with(f.read(), expected)
        except OSError as exc:
            why = f"{exc.__class__.__name__}: {exc}"
        except UnicodeDecodeError as exc:
            why = f"{exc.__class__.__name__}: {exc}"
        if why is None:
            continue
        verdict = committed_verdict(rel, expected, repo_root)
        if verdict == HEAD_BROKEN and suggest:
            # A pointer is a convenience; the report is the contract. Anything
            # unexpected here must cost the pointer, never the checker — a
            # crash makes the caller stage every file unexamined.
            try:
                why += restore_suggestion(rel, expected, repo_root)
            except Exception as exc:  # noqa: BLE001 - deliberately broad
                why += (" -- could not look for an earlier verifying version "
                        f"({exc.__class__.__name__})")
        found.append((rel, verdict, why))
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo-root", default=".",
                    help="directory the data/ paths are relative to")
    args = ap.parse_args(argv)

    for pattern, expected in CHECKS:
        for rel, verdict, why in problems_for(pattern, expected, args.repo_root):
            # Path first, verdict second, prose last — both machine-read fields
            # ahead of the one that contains arbitrary text. The caller builds
            # `git reset -- <path>` from field 1 and picks its wording from
            # field 2, so a path preceded by prose, or a verdict after a message
            # that may itself contain a tab, unstages the wrong thing or nothing.
            print(f"{rel}\t{verdict}\t{why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
