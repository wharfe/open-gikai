"""What the manual recovery scripts actually submit to the Batches API (#137).

``batch.py`` / ``bulk_batch.py`` are only ever run by hand, during a recovery.
test_determinism.py imports them and AST-sweeps them for a hand-rolled request,
but an AST sweep cannot follow data: ``req.get("params")["temperature"] = 0``
after a builder call passes it, and the first anyone would hear of it is a
recovery morning where every request comes back 400 (#51).

So these tests drive each script's real ``run`` up to the point where it submits
a batch, against conftest's fake client, and look at what reached
``batches.create``: every request's params must be exactly the summary layer's
API allowlist, with thinking disabled. This is the batch counterpart of
test_determinism.test_every_sync_call_sends_only_allowlisted_params.

Each test stops the run at the first ``batches.retrieve`` (the wait loop), so no
result parsing or assembly is exercised here — only what is sent.
"""

import json

import anthropic
import pytest

import batch
import bulk_batch

from .conftest import SUMMARY_LAYER_API_PARAMS
from .test_determinism import MEETING, REQUIRED_THINKING, _voted_meeting

DATE = "2026-05-14"
MODEL = "claude-x"

# Two meetings: a plain one, which asks for grouping only, and a procedural one
# whose text trips the outcome patterns, which asks for the outcome only (its
# single chair speech gives the grouping builder nothing to ask) — so both
# phase-1 builders are hit.
MEETINGS = [
    dict(MEETING, meetingId="m1"),
    dict(_voted_meeting(), meetingId="m2"),
]
# One thread per meeting, so phase 2 issues one summary request per meeting.
GROUPING = {
    "m1": {"threads": [{"topic": "T1", "speechOrders": [1, 2]}]},
    "m2": {"threads": [{"topic": "T2", "speechOrders": [1]}]},
}
# custom_id prefix -> how many requests of that kind the fixture must produce.
# Pinned so a builder that silently produces nothing cannot pass vacuously.
EXPECTED_PHASE1 = {"group": 1, "outcome": 1}
EXPECTED_PHASE2 = {"summary": 2}


class _Stop(Exception):
    """Raised from batches.retrieve: the run got past its submit."""


@pytest.fixture
def client(fake_client, monkeypatch):
    # No real key may reach anything, even the fake.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(anthropic, "Anthropic", lambda *a, **k: fake_client)

    def _stop(*_a, **_k):
        raise _Stop()

    monkeypatch.setattr(fake_client.messages.batches, "retrieve", _stop)
    return fake_client


def _submit(fake_client, run):
    """Run until the script submits and starts waiting. A refusal by the fake
    is recorded in rejected_requests and reported by _assert_sent, so the
    failure names the params rather than only the 400's text. Any other 400 is
    re-raised: swallowing it would let a failure after the submit pass."""
    try:
        run()
    except _Stop:
        pass
    except anthropic.BadRequestError:
        if not fake_client.messages.batches.rejected_requests:
            raise


def _assert_sent(fake_client, expected_kinds):
    batches = fake_client.messages.batches
    rejected = batches.rejected_requests
    assert not rejected, (
        "batch request params do not match the summary layer's allowlist: "
        f"sent {[sorted(r['params']) for r in rejected]}, expected exactly "
        f"{sorted(SUMMARY_LAYER_API_PARAMS)}"
    )
    sent = [req for call in batches.created_requests for req in call]
    kinds = {}
    for req in sent:
        prefix = req["custom_id"].split("_", 1)[0]
        kinds[prefix] = kinds.get(prefix, 0) + 1
    assert kinds == expected_kinds, (
        f"requests submitted per kind: {kinds}, expected {expected_kinds}"
    )
    for req in sent:
        params = req["params"]
        assert set(params) == SUMMARY_LAYER_API_PARAMS, (
            f"{req['custom_id']}: batch request params do not match the "
            f"summary layer's allowlist: sent {sorted(params)}, expected "
            f"exactly {sorted(SUMMARY_LAYER_API_PARAMS)}"
        )
        assert params["thinking"] == REQUIRED_THINKING, req["custom_id"]


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# batch.py — one date, two phases
# ---------------------------------------------------------------------------

def _batch_run(tmp_path):
    return lambda: batch.run(
        DATE, model=MODEL,
        raw_dir=str(tmp_path / "raw"),
        output_dir=str(tmp_path / "threads"),
        members_path=str(tmp_path / "members.json"),
        status_path=str(tmp_path / "status.json"),
        batch_dir=str(tmp_path / "batch"),
    )


def test_batch_phase1_submits_only_allowlisted_params(client, tmp_path):
    _write(tmp_path / "raw" / f"{DATE}.json", {"meetings": MEETINGS})
    _submit(client, _batch_run(tmp_path))
    _assert_sent(client, EXPECTED_PHASE1)


def test_batch_phase2_submits_only_allowlisted_params(client, tmp_path):
    _write(tmp_path / "raw" / f"{DATE}.json", {"meetings": MEETINGS})
    # Resume at phase 2, as a run that collected phase 1 would.
    _write(tmp_path / "batch" / DATE / "state.json",
           {"phase": "phase2_ready", "phase1_batch_id": "msgbatch_p1",
            "phase2_batch_id": None})
    _write(tmp_path / "batch" / DATE / "phase1_results.json",
           {"grouping": GROUPING, "outcomes": {}})
    _submit(client, _batch_run(tmp_path))
    _assert_sent(client, EXPECTED_PHASE2)


# ---------------------------------------------------------------------------
# bulk_batch.py — every pending date, two mega-batches
# ---------------------------------------------------------------------------

@pytest.fixture
def bulk_paths(tmp_path, monkeypatch):
    """bulk_batch reads repo-relative module constants; point them at tmp."""
    monkeypatch.setattr(bulk_batch, "RAW_DIR", str(tmp_path / "raw"))
    monkeypatch.setattr(bulk_batch, "THREADS_DIR", str(tmp_path / "threads"))
    monkeypatch.setattr(bulk_batch, "MEMBERS_PATH", str(tmp_path / "members.json"))
    monkeypatch.setattr(bulk_batch, "STATUS_PATH", str(tmp_path / "status.json"))
    monkeypatch.setattr(bulk_batch, "STATE_PATH",
                        str(tmp_path / "batch" / "bulk_state.json"))
    _write(tmp_path / "raw" / f"{DATE}.json", {"meetings": MEETINGS})
    return tmp_path


def test_bulk_phase1_submits_only_allowlisted_params(client, bulk_paths):
    _submit(client, lambda: bulk_batch.run_pipeline(model=MODEL, phase1_only=True))
    _assert_sent(client, EXPECTED_PHASE1)


def test_bulk_phase2_submits_only_allowlisted_params(client, bulk_paths):
    _write(bulk_paths / "batch" / "bulk_state.json",
           {"phase": "phase2_ready", "phase1_batch_ids": "msgbatch_p1",
            "dates": [DATE]})
    _write(bulk_paths / "batch" / "phase1_results.json",
           {"grouping": GROUPING, "outcomes": {}})
    _write(bulk_paths / "batch" / "date_meetings.json", {DATE: MEETINGS})
    _submit(client, lambda: bulk_batch.run_pipeline(model=MODEL))
    _assert_sent(client, EXPECTED_PHASE2)
