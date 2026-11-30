"""#76: one unreadable pending sidecar must hold ITS date, not the morning.

`batch_state.load_sidecar` used to catch FileNotFoundError only, so a truncated
sidecar raised JSONDecodeError out of `collect_pending_batches`, and one that
parsed into the wrong top-level type died a line later on `sidecar.get(...)`.
Either way the Collect step exited 1 under `set -e` and nothing was published —
for every date, not just the broken one.

What is lost when a sidecar cannot be read is the ability to assemble that one
date's in-flight batch. The answer that follows (same reasoning as the
`raw_unreadable` / `ThreadsFileUnreadable` rows in CLAUDE.md's reader table) is
HOLD: skip that date, leave the file exactly as it is, report it red, and keep
collecting every other date.
"""

import os

import pytest

from pipeline import batch_state as bs
import summarize
from tests.test_resume import (  # type: ignore
    _correct_hash,
    _run_collect,
    _sidecar_with_one_thread,
)

GOOD_RESULTS = {"s_abc_00": {"speeches": [{"speechOrder": 1, "tension": "確認",
                "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
                "commitments": []}}

# The two shapes #76 names, plus `null`: before the fix a sidecar that parsed
# to null came back as None, i.e. "no sidecar", and was skipped in silence.
BROKEN = {
    "truncated": '{"schema_version": 4, "date": "2026-05-13",',
    "array": '[{"date": "2026-05-13"}]',
    "null": "null",
}


@pytest.mark.parametrize("kind", sorted(BROKEN))
def test_load_sidecar_names_an_unreadable_file(tmp_path, kind):
    path = tmp_path / "2026-05-13.json"
    path.write_text(BROKEN[kind], encoding="utf-8")
    with pytest.raises(bs.SidecarUnreadable) as exc:
        bs.load_sidecar(str(path))
    assert "2026-05-13.json" in str(exc.value)


def test_load_sidecar_still_treats_a_missing_file_as_absent(tmp_path):
    assert bs.load_sidecar(str(tmp_path / "nope.json")) is None


@pytest.mark.parametrize("kind", sorted(BROKEN))
def test_an_unreadable_sidecar_holds_its_date_and_the_rest_still_publish(
        fake_client, tmp_path, monkeypatch, capsys, kind):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    pending = tmp_path / "pending"
    os.makedirs(pending, exist_ok=True)
    broken = pending / "2026-05-13.json"
    broken.write_text(BROKEN[kind], encoding="utf-8")
    before = broken.read_bytes()

    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          results=GOOD_RESULTS, existing_threads=0)

    # Collect did not crash, and the broken date is held — not abandoned, not
    # passed off as a publication verdict.
    assert result["hard_fail"] is False
    assert result["held_dates"] == ["2026-05-13"]
    assert result["abandoned_dates"] == []
    assert "2026-05-13" not in result["systemic_dates"] + result["suspect_dates"]
    assert [d["reason"] for d in result["diagnostics"]
            if d["date"] == "2026-05-13"] == ["sidecar_unreadable"]

    # The file is left byte-for-byte: it is the only record of a batch whose
    # results may still be collectable once someone repairs it.
    assert broken.read_bytes() == before

    # The neighbour was collected and its sidecar removed as usual.
    assert not os.path.exists(pending / "2026-05-14.json")
    assert os.path.exists(tmp_path / "threads" / "2026-05-14.json")

    # Red, and it names the file and does not send the reader to raw or the API.
    err = [line for line in capsys.readouterr().out.splitlines()
           if line.startswith("::error::") and "2026-05-13" in line]
    assert len(err) == 1, err
    assert "sidecar_unreadable" in err[0]
    assert "2026-05-13.json" in err[0]
    assert "rebuilding from today's raw" not in err[0]
    assert "git rm" not in err[0]
    # Nothing was parsed: "batch=None" would read as "nothing in flight".
    assert "batch=None" not in err[0]


def test_the_guard_catches_only_an_unreadable_sidecar(
        fake_client, tmp_path, monkeypatch):
    """The guard covers "this file cannot be read as a sidecar", nothing wider:
    any other exception out of load_sidecar is a bug of ours and must still
    crash loudly rather than be filed as a hold. Raised from load_sidecar
    itself, so widening the except clause around it turns this red."""
    def boom(path):
        raise RuntimeError("bug")
    monkeypatch.setattr(summarize.bs, "load_sidecar", boom)
    with pytest.raises(RuntimeError):
        _run_collect(fake_client, tmp_path, monkeypatch,
                     sidecars=[_sidecar_with_one_thread(_correct_hash())],
                     results=GOOD_RESULTS, existing_threads=0)
