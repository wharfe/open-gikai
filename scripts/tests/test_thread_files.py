"""The data/threads/ file predicate has one definition per language (#53).

`.progress.json` is summarize.py's resume sidecar: a dict living next to the
per-date thread arrays. Every reader of data/threads/ must skip it, and the
predicate used to be copied into each reader — #52's crash moved from one
script to the next because only one copy was fixed. These tests pin:

* the Python helper and the JS module agree on every name below;
* real readers on both sides go through them, so a sidecar in the directory
  does not break them (and would, if the exclusion were dropped);
* the readers consolidated in #53 hold no copy of their own.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from pipeline.thread_files import is_thread_file

REPO = Path(__file__).resolve().parents[2]
JS_MODULE = REPO / "src" / "lib" / "thread-files.mjs"

NAMES = {
    "2026-05-14.json": True,
    "2026-05-14.progress.json": False,
    "2026-05-14.json.tmp": False,
    ".DS_Store": False,
    "README.md": False,
    "progress.json": True,   # no dot before "progress": a date file, not a sidecar
}

THREAD = {
    "date": "2026.05.14",
    "house": "衆議院",
    "committee": "予算委員会",
    "speeches": [{"speaker": "x"}],
}


def test_python_predicate():
    assert {n: is_thread_file(n) for n in NAMES} == NAMES


def test_manifest_counts_the_files_the_site_reads():
    """The deploy manifest and verify-site count with check_mcp_freshness's
    predicate (committed_index). It is a deliberate copy (it mirrors the MCP
    server), so pin that it agrees with the shared one: otherwise narrowing
    isThreadFile leaves __deployment.json counting files the site never
    renders, with every other test green."""
    from check_mcp_freshness import _is_a_file_the_server_reads
    assert {n: _is_a_file_the_server_reads(n) for n in NAMES} == NAMES


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    return node


def test_js_predicate_agrees_with_python():
    script = (
        f"const m = await import({json.dumps(JS_MODULE.as_uri())});"
        f"const names = {json.dumps(list(NAMES))};"
        "console.log(JSON.stringify(Object.fromEntries("
        "names.map((n) => [n, m.isThreadFile(n)]))));"
    )
    out = subprocess.run(
        [_node(), "--input-type=module", "-e", script],
        capture_output=True, text=True, check=True,
    ).stdout
    assert json.loads(out) == NAMES


def _threads_dir_with_sidecar(root: Path) -> None:
    threads = root / "data" / "threads"
    threads.mkdir(parents=True)
    (threads / "2026-05-14.json").write_text(
        json.dumps([THREAD], ensure_ascii=False), encoding="utf-8")
    (threads / "2026-05-14.progress.json").write_text(
        json.dumps({"completed": ["m1"], "failed": ["m2"]}), encoding="utf-8")


def test_gen_status_skips_the_sidecar(tmp_path):
    """A Python reader through the shared helper (cwd-relative paths)."""
    _threads_dir_with_sidecar(tmp_path)
    subprocess.run(
        [sys.executable, str(REPO / "scripts" / "gen_status.py")],
        cwd=tmp_path, capture_output=True, text=True, check=True,
    )
    status = json.loads((tmp_path / "data" / "status.json").read_text("utf-8"))
    assert sorted(k for k in status if k != "_summary") == ["2026-05-14"]
    assert status["_summary"]["totalThreads"] == 1


def test_generate_sitemap_skips_the_sidecar(tmp_path):
    """A JS reader through the shared module (cwd-relative paths)."""
    _threads_dir_with_sidecar(tmp_path)
    (tmp_path / "data" / "members.json").write_text("{}", encoding="utf-8")
    (tmp_path / "public").mkdir()
    res = subprocess.run(
        [_node(), str(REPO / "scripts" / "generate-sitemap.mjs")],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert res.returncode == 0, res.stderr
    # The script also skips any non-array it opens, so exit 0 alone would pass
    # without the predicate. What the predicate buys is never opening the
    # sidecar at all.
    assert ".progress.json" not in res.stderr, res.stderr


# Readers whose own copy of the predicate #53 removed. Copies that stay on
# purpose, and why:
# * apps/mcp/src/lib/data.ts and apps/mcp/scripts/copy-data.mjs — `vercel
#   deploy` uploads apps/mcp alone, so they cannot import from the repo root;
# * scripts/check_mcp_freshness.py — mirrors the MCP server's copy (its
#   agreement is pinned by test_manifest_counts_the_files_the_site_reads);
# * e2e/member-profile.spec.ts — an existing test, left out of #53's scope.
CONSOLIDATED = [
    "scripts/validate-data.mjs",
    "scripts/generate-feeds.js",
    "scripts/generate-sitemap.mjs",
    "src/lib/data.ts",
    "scripts/enrich-news.py",
    "scripts/gen_status.py",
    "scripts/summarize.py",
    "scripts/bulk_batch.py",
    "scripts/bulk_ingest.py",
    "scripts/enrich-members.mjs",
]


@pytest.mark.parametrize("rel", CONSOLIDATED)
def test_no_local_copy_of_the_predicate(rel):
    src = (REPO / rel).read_text(encoding="utf-8")
    for needle in ('endsWith(".progress.json")', 'endswith(".progress.json")'):
        assert needle not in src, f"{rel} defines its own copy; use the shared one"
    # No copy is not enough: a reader that drops the filter altogether is
    # #52's failure. Each one must still import and call the shared predicate.
    if rel.endswith(".py"):
        assert "from pipeline.thread_files import is_thread_file" in src, rel
        assert "is_thread_file(" in src, f"{rel} imports but never calls it"
    else:
        assert "thread-files.mjs" in src, rel
        assert "isThreadFile(" in src or "filter(isThreadFile)" in src, (
            f"{rel} imports but never calls it")
