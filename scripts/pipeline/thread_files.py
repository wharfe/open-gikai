"""Which files in data/threads/ are published per-date thread files (#53).

``summarize.py`` writes a resume sidecar, ``{date}.progress.json``, into the
same directory. It is a dict, not a thread array, so every reader that walks
``data/threads/`` has to skip it. That predicate used to be copied into each
reader, and copies break one at a time (#52).

Single source of truth for the Python side. The JS side has its own single
copy in ``src/lib/thread-files.mjs``; the two languages cannot share one.
"""

from __future__ import annotations


def is_thread_file(fname: str) -> bool:
    """A published per-date threads file, not a sidecar of one."""
    return fname.endswith(".json") and not fname.endswith(".progress.json")
