import pytest

from pipeline import batch_state as bs
import summarize


@pytest.fixture(autouse=True)
def _no_annotations_by_default(monkeypatch):
    """Keep fake ``::error::`` lines out of a real CI run (#67).

    A fixture, not a delenv inside ``_run_collect``: it runs before the test
    body, so a test that sets GITHUB_ACTIONS itself keeps its value.
    """
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


def _prep(meeting_id, threads):
    """Mimic prepare_meeting_for_batch's output shape."""
    return {
        "meeting_id": meeting_id,
        "outcome": {"result": None, "resolution": None, "status": "ongoing"},
        "pending": [
            {
                "custom_id": t["custom_id"],
                "meeting": {"house": "参議院", "meeting": "外交防衛委員会"},
                "thread_info": t["thread_info"],
                "thread_speeches": t["speeches"],
            }
            for t in threads
        ],
    }


def test_build_manifest_meetings_captures_full_thread_info_and_hash():
    threads = [{
        "custom_id": "s_abc_00",
        "thread_info": {"topic": "T", "topicTag": "tag", "topicColor": "#111",
                        "summary": "s", "speechOrders": [1, 2]},
        "speeches": [{"speechOrder": 1, "speech": "a"}, {"speechOrder": 2, "speech": "b"}],
    }]
    prepared = [_prep("M1", threads)]
    manifest = summarize.build_manifest_meetings(prepared, model="claude-x")
    assert len(manifest) == 1
    m = manifest[0]
    assert m["meeting_id"] == "M1"
    t = m["threads"][0]
    assert t["custom_id"] == "s_abc_00"
    assert t["thread_idx"] == 0
    assert t["thread_info"]["topicTag"] == "tag"   # FULL thread_info, not a subset
    assert t["speechOrders"] == [1, 2]
    assert t["input_hash"].startswith("sha256:")


def _recently_submitted():
    """An hour ago, relative to the real clock.

    Not a fixed timestamp. Since #69 every sidecar's age is checked at the top of
    collect_pending_batches, so a hardcoded ``submitted_at`` is a time bomb: it
    ages past ABANDON_AGE_DAYS as real time passes and every test that does not
    pin ``_utcnow_iso`` silently starts exercising the abandon path instead of
    the one it was written for. That is not hypothetical — the previous constant
    (2026-06-11) crossed the threshold in July 2026. Tests that need an old
    sidecar pin both the clock and this field.
    """
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _sidecar_with_one_thread(input_hash):
    return {
        # Must track bs.SCHEMA_VERSION: a sidecar labelled with an older schema is
        # refused outright, so hardcoding 1 here would silently stop exercising
        # every collect/repair path the moment the schema moves.
        "schema_version": bs.SCHEMA_VERSION,
        "date": "2026-05-14", "model": "claude-x",
        "retry_count": 0,
        "attempts": [{"batch_id": "b1", "submitted_at": _recently_submitted(),
                      "terminal_status": None, "terminal_at": None}],
        "meetings": [{
            "meeting_id": "M1",
            "outcome": {"result": None, "resolution": None, "status": "ongoing"},
            "threads": [{
                "custom_id": "s_abc_00", "thread_idx": 0,
                "thread_info": {"topic": "T", "topicTag": "tag", "topicColor": "#111",
                                "summary": "s", "speechOrders": [1]},
                "speechOrders": [1], "input_hash": input_hash,
            }],
        }],
    }


def _meeting():
    return {"meetingId": "M1", "house": "参議院", "meeting": "外交防衛委員会",
            "date": "2026-05-14", "source": "ndl",
            "speeches": [{"speechOrder": 1, "speech": "a", "speaker": "X",
                          "speakerGroup": "G", "speakerPosition": "P",
                          "speechURL": "http://x"}]}


def _correct_hash():
    m = _meeting()
    ti = {"topic": "T", "topicTag": "tag", "topicColor": "#111", "summary": "s",
          "speechOrders": [1]}
    req = summarize.build_summary_request(m, ti, [m["speeches"][0]], "s_abc_00", "claude-x")
    return bs.compute_input_hash(req["params"])


def test_assemble_from_manifest_success():
    sidecar = _sidecar_with_one_thread(_correct_hash())
    results = {"s_abc_00": {"speeches": [{"speechOrder": 1, "tension": "確認",
               "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
               "commitments": []}}
    threads, ok, _ = summarize.assemble_from_manifest(
        sidecar, {"M1": _meeting()}, results, members={}, thread_counter=0,
    )
    assert ok is True
    assert len(threads) == 1
    assert threads[0]["topicTag"] == "tag"


@pytest.mark.parametrize("answered", [[1, 2], [2]])
def test_a_thread_that_leaves_speeches_out_says_so(answered, caplog):
    """A schema makes a short answer valid JSON, so nothing else would tell (#169)."""
    speech = _meeting()["speeches"][0]
    raw = {o: dict(speech, speechOrder=o) for o in (1, 2)}
    info = {"topic": "T", "speechOrders": [1, 2, 99]}      # 99 is not in raw
    with caplog.at_level("WARNING"):
        thread = summarize.assemble_thread(
            _meeting(), info, [{"speechOrder": o} for o in answered], raw, {}, "t_x_00")
    assert len(thread["speeches"]) == len(answered)
    said = [r.getMessage() for r in caplog.records if "publishes" in r.getMessage()]
    if answered == [1, 2]:
        assert said == []
    else:
        assert len(said) == 1 and "1 of the 2" in said[0] and "left out: [1]" in said[0]


def test_assemble_fails_on_hash_mismatch():
    sidecar = _sidecar_with_one_thread("sha256:deadbeef")  # wrong
    results = {"s_abc_00": {"speeches": [{"speechOrder": 1}], "commitments": []}}
    threads, ok, _ = summarize.assemble_from_manifest(
        sidecar, {"M1": _meeting()}, results, members={}, thread_counter=0,
    )
    assert ok is False


def test_assemble_fails_on_missing_result():
    sidecar = _sidecar_with_one_thread(_correct_hash())
    threads, ok, _ = summarize.assemble_from_manifest(
        sidecar, {"M1": _meeting()}, results={}, members={}, thread_counter=0,
    )
    assert ok is False


def test_assembly_reports_a_missing_result_as_a_thread_scoped_diagnostic():
    sidecar = _sidecar_with_one_thread(_correct_hash())   # correct hash: we want
                                                          # to reach the result check
    threads, ok, diagnostic = summarize.assemble_from_manifest(
        sidecar, {"M1": _meeting()}, results={}, members={}, thread_counter=0,
    )
    assert (threads, ok) == ([], False)
    assert diagnostic["reason"] == "missing_result"
    assert diagnostic["scope"] == "thread"
    assert diagnostic["meeting_id"] == "M1"
    assert diagnostic["custom_id"] == "s_abc_00"


def test_assembly_reports_a_hash_mismatch_before_it_looks_for_results():
    """Order matters: the hash is checked first, so a stale sidecar reports
    hash_mismatch even when the results are also absent. An annotation that
    said missing_result here would send the reader to the API instead of raw."""
    sidecar = _sidecar_with_one_thread("sha256:deadbeef")
    threads, ok, diagnostic = summarize.assemble_from_manifest(
        sidecar, {"M1": _meeting()}, results={}, members={}, thread_counter=0,
    )
    assert diagnostic["reason"] == "hash_mismatch"
    assert diagnostic["scope"] == "thread"


def test_assembly_reports_a_missing_meeting_without_a_custom_id():
    """raw_missing happens before the thread loop, so there is no custom_id.

    Filling one in would point an annotation at a thread that was never
    examined — the same fiction this design refuses to put in the tally.
    """
    sidecar = _sidecar_with_one_thread(_correct_hash())
    threads, ok, diagnostic = summarize.assemble_from_manifest(
        sidecar, meetings_by_id={}, results={}, members={}, thread_counter=0,
    )
    assert (threads, ok) == ([], False)
    assert diagnostic["reason"] == "raw_missing"
    assert diagnostic["scope"] == "meeting"
    assert diagnostic["meeting_id"] == "M1"
    assert diagnostic["custom_id"] is None


def test_assembly_returns_no_diagnostic_when_it_succeeds():
    """The diagnostic must be None on success, not an empty dict."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    results = {"s_abc_00": {"speeches": [{"speechOrder": 1, "tension": "確認",
               "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
               "commitments": []}}
    threads, ok, diagnostic = summarize.assemble_from_manifest(
        sidecar, {"M1": _meeting()}, results, members={}, thread_counter=0,
    )
    assert ok is True
    assert diagnostic is None


import os


def test_run_batch_phase_persists_sidecar_when_pending(fake_client, tmp_path, monkeypatch):
    # One meeting, grouping stubbed to a single thread; batch stays in_progress.
    monkeypatch.setattr(summarize, "group_meeting",
                        lambda c, m, model: [{"topic": "T", "topicTag": "tag",
                                              "topicColor": "#111", "summary": "s",
                                              "speechOrders": [1]}])
    # **kwargs: extract_meeting_outcome takes outcome_stats since #60, and a
    # stub that refuses it makes the caller report "Failed to prepare" instead.
    monkeypatch.setattr(summarize, "extract_meeting_outcome",
                        lambda c, m, **kw: {"result": None, "resolution": None,
                                            "status": "ongoing"})
    pending_dir = str(tmp_path / "pending")
    meeting = _meeting()
    fake_client.messages.batches.statuses["msgbatch_fake_0001"] = "in_progress"

    phase = summarize.run_batch_phase(
        fake_client, [meeting], {"completed": [], "failed": []},
        members={}, model="claude-x", date_str="2026-05-14", thread_counter=0,
        batch_timeout_seconds=0, batch_poll_seconds=0,
        pending_dir=pending_dir, ci_commit=False,
    )
    assert phase["pending"] is True
    assert phase["threads"] == []
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc is not None
    assert bs.current_batch_id(sc) == "msgbatch_fake_0001"
    assert sc["meetings"][0]["threads"][0]["input_hash"].startswith("sha256:")


def test_collect_assembles_ended_and_deletes_sidecar(fake_client, tmp_path, monkeypatch):
    pending_dir = str(tmp_path / "pending")
    threads_dir = str(tmp_path / "threads")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    # Write raw for the date so collect can re-fetch from disk.
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    # Sidecar with a correct hash, batch now ended with a result.
    sidecar = _sidecar_with_one_thread(_correct_hash())
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    import json as J
    b.results_by_id["b1"] = [_ResultEntry("s_abc_00", "succeeded",
        text=J.dumps({"speeches": [{"speechOrder": 1, "tension": "確認",
        "summaries": {"easy": "e", "teen": "t", "adult": "a"}}], "commitments": []}))]

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["hard_fail"] is False
    assert not os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))
    assert os.path.exists(os.path.join(threads_dir, "2026-05-14.json"))


def test_a_retry_exhausted_sidecar_is_held_not_a_hard_fail(fake_client, tmp_path):
    """T2d, entry path. Three genuine resubmits have failed and a human is needed
    — but Collect exits 1 under `set -e`, which skips summarize/commit/push for
    every OTHER date too. That was tolerable while one sidecar skipped Summarize
    anyway; with the per-date gate it is the #52 amplification again."""
    pending_dir = str(tmp_path / "pending")
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = 3
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"),
        raw_dir=str(tmp_path / "r"),
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["hard_fail"] is False
    assert result["held_dates"] == ["2026-05-14"]
    assert fake_client.messages.batches.created_requests == []
    kept = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert kept["blocked"]["reason"] == "retry_exhausted"


def test_the_third_failed_resubmit_becomes_held_in_the_same_run(fake_client, tmp_path, monkeypatch):
    """T2d, threshold path. The count reaches 3 inside _apply_failure_policy; it
    must convert to retry_exhausted there and not submit a fourth batch."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = 2
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[sidecar], results={}, existing_threads=0)
    assert result["hard_fail"] is False
    assert result["held_dates"] == ["2026-05-14"]
    assert fake_client.messages.batches.created_requests == []
    kept = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert kept["retry_count"] == 3
    assert kept["blocked"]["reason"] == "retry_exhausted"


def test_a_held_sidecar_does_not_stop_the_next_one(fake_client, tmp_path, monkeypatch):
    """T2c's real point. `hard_fail = True; continue` returned exit 1 at the end,
    so every later sidecar's work was thrown away with the run. Holding must be
    per-sidecar."""
    stale = _sidecar_with_one_thread(_correct_hash())
    stale["schema_version"] = 1
    stale["date"] = "2026-05-13"
    stale["attempts"][-1]["batch_id"] = "b0"
    good = _sidecar_with_one_thread(_correct_hash())
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[stale, good],
                          results={"s_abc_00": {"speeches": [{"speechOrder": 1,
                                   "tension": "確認",
                                   "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
                                   "commitments": []}},
                          existing_threads=0)
    assert result["hard_fail"] is False
    assert result["held_dates"] == ["2026-05-13"]
    # The good sidecar was collected and removed despite the held one above it.
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_collect_survives_expired_results_and_resubmits(fake_client, tmp_path):
    """An 'ended' batch whose results have expired (results_url gone) must not
    crash the run. With raw still available, it resubmits from the manifest."""
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    sidecar = _sidecar_with_one_thread(_correct_hash())  # current batch id "b1"
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    b.expired_results.add("b1")          # results_url is gone -> .results() raises
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["hard_fail"] is False
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc is not None                       # kept — resubmitted, not abandoned
    assert sc["retry_count"] == 1
    assert bs.current_batch_id(sc) == "msgbatch_resub_1"


def test_collect_abandons_uncollectable_old_sidecar(fake_client, tmp_path, monkeypatch):
    """Raw has aged out of the fetch window (no raw on disk) and the sidecar is
    older than the abandon threshold -> it is structurally unrecoverable and must
    be deleted, not kept forever nor crash on expired results."""
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)                          # empty — no raw for the date
    sidecar = _sidecar_with_one_thread(_correct_hash())
    # Last attempt submitted 2026-06-13 -> ~32 days old at the pinned "now".
    sidecar["attempts"][-1]["submitted_at"] = "2026-06-13T21:35:21Z"
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    b.expired_results.add("b1")                   # results also expired

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["hard_fail"] is False
    assert not os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))  # abandoned


def test_collect_keeps_young_sidecar_when_raw_missing(fake_client, tmp_path, monkeypatch):
    """Raw missing but the sidecar is still young (within the fetch window) — the
    miss may be transient (raw not fetched this run), so keep it for next time."""
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)                          # empty — no raw for the date
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["attempts"][-1]["submitted_at"] = "2026-07-14T00:00:00Z"  # ~1 day old
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["hard_fail"] is False
    assert os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))  # kept


def test_collect_resubmits_on_expired(fake_client, tmp_path):
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    sidecar = _sidecar_with_one_thread(_correct_hash())  # current batch id "b1"
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "expired"
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["hard_fail"] is False
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc is not None                       # kept — resubmitted, not abandoned
    assert sc["retry_count"] == 1               # the expired batch counted once
    assert bs.current_batch_id(sc) == "msgbatch_resub_1"  # a new attempt was pushed
    assert len(sc["attempts"]) == 2


def test_a_canceled_batch_whose_raw_changed_is_blocked_not_resubmitted(
        fake_client, tmp_path):
    """The terminal-status door into the resubmit path.

    Verification lives on the ended path, so a canceled batch used to reach
    _rebuild_requests_from_manifest without anyone checking the hash — and that
    function only looks for missing raw and speechOrder gaps. "canceled + the raw
    changed" therefore spent a retry and paid for a batch that the next morning's
    verification was guaranteed to reject. Found by a cross-family review after
    seven same-family passes missed it; the ended-path tests cannot see it.
    """
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread("sha256:stale"))
    b = fake_client.messages.batches
    b.statuses["b1"] = "canceled"
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert b.created_requests == []
    assert result["held_dates"] == ["2026-05-14"]
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc["retry_count"] == 0
    assert sc["blocked"]["reason"] == "hash_mismatch"


# --- Truncated batch results (regression: 2026-06-16 deadlock) ---------------
#
# Two of that date's 90 requests hit max_tokens and returned unparseable JSON.
# Assembly is all-or-nothing, so the 88 good summaries were discarded and the
# whole batch was resubmitted — repeatedly, since the same request truncates
# again. The repair pass re-issues only the unusable requests, at a higher
# ceiling, before assembly runs.

_GOOD_BODY = {
    "speeches": [{"speechOrder": 1, "tension": "確認",
                  "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
    "commitments": [],
}


def _pending_with_truncated_result(fake_client, tmp_path, stop_reason="max_tokens"):
    """One-thread sidecar whose batch came back truncated (unparseable)."""
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    sidecar = _sidecar_with_one_thread(_correct_hash())
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [_ResultEntry(
        "s_abc_00", "succeeded",
        text='{"speeches": [{"speechOrder": 1, "tensi',   # cut mid-JSON
        stop_reason=stop_reason,
    )]
    return pending_dir, raw_dir


def test_collect_repairs_truncated_result_instead_of_resubmitting(fake_client, tmp_path):
    import json as J
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    threads_dir = str(tmp_path / "threads")
    fake_client.messages.create_text = J.dumps(_GOOD_BODY)

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False
    # Repaired and assembled: sidecar gone, threads written, no resubmit.
    assert not os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))
    assert os.path.exists(os.path.join(threads_dir, "2026-05-14.json"))
    assert fake_client.messages.batches.created_requests == []
    # The re-issue used the larger ceiling.
    assert len(fake_client.messages.create_calls) == 1
    from pipeline.summarizer import SUMMARY_RETRY_MAX_TOKENS
    call = fake_client.messages.create_calls[0]
    assert call["max_tokens"] == SUMMARY_RETRY_MAX_TOKENS
    # ...and opted out of the SDK's non-streaming guard, which otherwise raises a
    # bare ValueError before the request is sent. Without this the whole repair
    # path is dead code that crashes the run (the fake client reproduces the
    # guard, so dropping the timeout fails this test rather than shipping).
    assert "timeout" in call


def test_repair_defers_on_transient_api_error(fake_client, tmp_path):
    """A 429/529/connection blip must NOT read as a repair failure: that fails
    assembly, resubmits all N, and spends one of the three retry slots. The next
    run collects the same ended batch for free instead."""
    import anthropic
    import pytest as _pytest
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)

    def _boom(**params):
        raise anthropic.APIConnectionError(request=None)

    fake_client.messages.create = _boom

    with _pytest.raises(anthropic.APIConnectionError):
        summarize.collect_pending_batches(
            fake_client, members={}, model="claude-x",
            pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
            budget_seconds=0, poll_seconds=0, ci_commit=False,
        )

    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc is not None
    assert sc["retry_count"] == 0                        # budget untouched
    assert fake_client.messages.batches.created_requests == []   # no resubmit


def test_repair_rejects_reissue_covering_none_of_its_speeches(fake_client, tmp_path):
    """Zero overlap with the manifest is not a judgement call: assemble_thread
    would return None and fail the date anyway, so it counts as a failed
    re-issue rather than a stored result."""
    import json as J
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    threads_dir = str(tmp_path / "threads")
    # Manifest says speechOrders == [1]; the re-issue covers a different order.
    fake_client.messages.create_text = J.dumps({
        "speeches": [{"speechOrder": 7, "tension": "確認",
                      "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
        "commitments": [],
    })
    b = fake_client.messages.batches
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert not os.path.exists(os.path.join(threads_dir, "2026-05-14.json"))
    assert bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json")) is not None


def test_repair_accepts_a_partially_covering_reissue(fake_client, tmp_path, caplog):
    """Deliberate: the prompt never promises one entry per input speech and batch
    results are held to no such bar, so rejecting a partial re-issue would resubmit
    all N and deterministically fail — #46's deadlock, re-entered. Accept it and
    say so, because losing a whole date is worse than a thread that is short."""
    import json as J
    import logging
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    threads_dir = str(tmp_path / "threads")
    os.makedirs(raw_dir)

    meeting = _meeting()
    meeting["speeches"] = [
        {"speechOrder": i, "speech": f"speech-{i}", "speaker": "X",
         "speakerGroup": "G", "speakerPosition": "P", "speechURL": "http://x"}
        for i in (1, 2)
    ]
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        J.dump({"meetings": [meeting]}, f, ensure_ascii=False)

    ti = {"topic": "T", "topicTag": "tag", "topicColor": "#111", "summary": "s",
          "speechOrders": [1, 2]}
    req = summarize.build_summary_request(
        meeting, ti, meeting["speeches"], "s_abc_00", "claude-x")
    sidecar = _sidecar_with_one_thread(bs.compute_input_hash(req["params"]))
    sidecar["meetings"][0]["threads"][0]["thread_info"] = ti
    sidecar["meetings"][0]["threads"][0]["speechOrders"] = [1, 2]
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)

    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [_ResultEntry(
        "s_abc_00", "succeeded", text='{"speeches": [{"speechOr',
        stop_reason="max_tokens")]
    # Covers order 1 but not order 2 — a strict subset, the discriminating case.
    fake_client.messages.create_text = J.dumps({
        "speeches": [{"speechOrder": 1, "tension": "確認",
                      "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
        "commitments": [],
    })

    with caplog.at_level(logging.WARNING):
        result = summarize.collect_pending_batches(
            fake_client, members={}, model="claude-x",
            pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
            budget_seconds=0, poll_seconds=0, ci_commit=False,
        )

    assert result["hard_fail"] is False
    assert os.path.exists(os.path.join(threads_dir, "2026-05-14.json"))   # accepted
    assert b.created_requests == []                                       # no resubmit
    assert "covers 1/2 manifest speeches" in caplog.text                  # and reported


def test_repair_targets_a_result_that_parsed_but_has_no_speeches(fake_client, tmp_path):
    """Valid JSON with an empty speeches array is truthy, so it used to slip past
    the repair pass — then assemble_thread returns None and the date takes the
    full-resubmit path that fails identically every run."""
    import json as J
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    threads_dir = str(tmp_path / "threads")
    b = fake_client.messages.batches
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [_ResultEntry(
        "s_abc_00", "succeeded",
        text='{"speeches": [], "commitments": []}',    # parses, but empty
        stop_reason="end_turn",
    )]
    fake_client.messages.create_text = J.dumps(_GOOD_BODY)

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False
    assert len(fake_client.messages.create_calls) == 1        # it WAS repaired
    assert os.path.exists(os.path.join(threads_dir, "2026-05-14.json"))
    assert b.created_requests == []


def test_repair_swallows_a_deterministic_api_error_and_keeps_going(fake_client, tmp_path):
    """The mirror of the transient case: a 4xx is deterministic, so aborting the
    run on it would skip every later sidecar for nothing. Log and move on."""
    import anthropic
    import httpx2
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)

    def _bad_request(**params):
        raise anthropic.BadRequestError(
            "bad", response=httpx2.Response(400, request=httpx2.Request("POST", "http://x")),
            body=None,
        )

    fake_client.messages.create = _bad_request
    b = fake_client.messages.batches
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False                       # no crash, loop completed
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc["retry_count"] == 1              # fell through to the resubmit path


def test_repair_stops_when_its_own_budget_is_gone(fake_client, tmp_path):
    """The budget gates starting a new re-issue, so an exhausted one must spend
    nothing at all rather than overrunning the CI job."""
    import json as J
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    sidecar = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    meetings_by_id = summarize._load_meetings_for_date("2026-05-14", raw_dir)
    fake_client.messages.create_text = J.dumps(_GOOD_BODY)
    results = {"s_abc_00": None}

    repaired = summarize._repair_unusable_results(
        fake_client, sidecar, meetings_by_id, results, "claude-x",
        budget_seconds=0,
    )

    assert repaired == 0
    assert fake_client.messages.create_calls == []
    assert results["s_abc_00"] is None


def test_collect_holds_a_sidecar_from_an_older_schema(fake_client, tmp_path):
    """v1 hashes were computed over a different param set, so every thread would
    fail verification. Silently resubmitting burns a retry slot per run until the
    date is permanently lost, so refuse loudly and leave it rescuable by hand.
    Loudly now means held + red, not exit 1: since #44 the per-date gate lets the
    other dates publish, so stopping the job buys nothing and costs a morning.
    """
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    path = os.path.join(pending_dir, "2026-05-14.json")
    sc = bs.load_sidecar(path)
    sc["schema_version"] = 1
    bs.save_sidecar(path, sc)

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False              # was: is True
    assert result["held_dates"] == ["2026-05-14"]    # new
    kept = bs.load_sidecar(path)
    # KEEP these three verbatim. BLOCKED writes the `blocked` marker, so the
    # sidecar file does change — but retry_count must still be untouched and
    # neither the batch API nor the sync API may be called. Deleting them
    # because "the sidecar is written now" would drop the guarantees the test
    # exists for.
    assert kept is not None and kept["retry_count"] == 0
    assert fake_client.messages.batches.created_requests == []
    assert fake_client.messages.create_calls == []
    assert kept["blocked"]["reason"] == "stale_schema"   # new


def test_collect_holds_a_schema_stale_sidecar_missing_its_date_field(fake_client, tmp_path):
    """is_current_schema() being False means the sidecar's shape is not
    guaranteed — that is exactly why it is held rather than trusted. A sidecar
    missing "date" entirely (not just an old schema_version) used to raise
    KeyError on ``sidecar["date"]``, which crashes Collect under ``set -e`` and
    takes the whole morning's publish down with it — the failure mode #65
    removed. The date must be recovered from the sidecar's filename instead.
    """
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(pending_dir)
    os.makedirs(raw_dir)
    path = os.path.join(pending_dir, "2026-05-14.json")
    bs.save_sidecar(path, {"schema_version": 1, "meetings": [], "attempts": []})

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False
    assert result["held_dates"] == ["2026-05-14"]      # recovered from filename
    kept = bs.load_sidecar(path)
    assert kept is not None and kept["blocked"]["reason"] == "stale_schema"


def test_repair_preserves_the_good_results_alongside_the_bad(fake_client, tmp_path):
    """The heart of #46: on 2026-06-16, 2 bad results out of 90 threw away the 88
    good ones. Two threads here, one good and one truncated — the good body must
    be assembled unmodified (only the bad one is re-issued)."""
    import json as J
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    threads_dir = str(tmp_path / "threads")
    os.makedirs(raw_dir)

    meeting = _meeting()
    meeting["speeches"] = [
        {"speechOrder": i, "speech": f"speech-{i}", "speaker": "X",
         "speakerGroup": "G", "speakerPosition": "P", "speechURL": "http://x"}
        for i in (1, 2)
    ]
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        J.dump({"meetings": [meeting]}, f, ensure_ascii=False)

    threads = []
    for i in (1, 2):
        ti = {"topic": f"T{i}", "topicTag": "tag", "topicColor": "#111",
              "summary": "s", "speechOrders": [i]}
        req = summarize.build_summary_request(
            meeting, ti, [meeting["speeches"][i - 1]], f"s_abc_{i:02d}", "claude-x")
        threads.append({
            "custom_id": f"s_abc_{i:02d}", "thread_idx": i - 1, "thread_info": ti,
            "speechOrders": [i], "input_hash": bs.compute_input_hash(req["params"]),
        })
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"][0]["threads"] = threads
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)

    def _body(order, adult):
        return J.dumps({
            "speeches": [{"speechOrder": order, "tension": "確認",
                          "summaries": {"easy": "e", "teen": "t", "adult": adult}}],
            "commitments": [],
        })

    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [
        _ResultEntry("s_abc_01", "succeeded", text=_body(1, "GOOD-FROM-BATCH")),
        _ResultEntry("s_abc_02", "succeeded", text='{"speeches": [{"speechOr',
                     stop_reason="max_tokens"),
    ]
    fake_client.messages.create_text = _body(2, "REPAIRED")

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False
    assert b.created_requests == []                       # no full resubmit
    # Only the bad one was re-issued.
    assert len(fake_client.messages.create_calls) == 1
    with open(os.path.join(threads_dir, "2026-05-14.json"), encoding="utf-8") as f:
        written = J.load(f)
    adults = sorted(t["speeches"][0]["summaries"]["adult"] for t in written)
    assert adults == ["GOOD-FROM-BATCH", "REPAIRED"]


def test_repair_falls_back_to_resubmit_when_reissue_also_truncates(fake_client, tmp_path):
    import json as J
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    fake_client.messages.create_text = J.dumps(_GOOD_BODY)
    fake_client.messages.create_stop_reason = "max_tokens"   # still too long
    b = fake_client.messages.batches
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["hard_fail"] is False
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc is not None                 # kept for another attempt
    assert sc["retry_count"] == 1
    assert bs.current_batch_id(sc) == "msgbatch_resub_1"


def test_repair_logs_how_an_unreadable_reissue_ended(fake_client, tmp_path, caplog):
    """On 2026-12-27 the re-issue broke too, and its log line said only that the
    caller had not passed a stop_reason (#169)."""
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    fake_client.messages.create_text = '{"speeches": [{"quote": "a"b"}]}'
    b = fake_client.messages.batches
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    with caplog.at_level("ERROR"):
        summarize.collect_pending_batches(
            fake_client, members={}, model="claude-x",
            pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
            budget_seconds=0, poll_seconds=0, ci_commit=False,
        )

    lines = [r.getMessage() for r in caplog.records
             if "could not parse re-issued" in r.getMessage()]
    assert len(lines) == 1
    assert "stop_reason=end_turn" in lines[0]


def test_repair_refuses_to_reissue_on_hash_mismatch(fake_client, tmp_path):
    """Raw revised since submission: nothing may be re-issued.

    Since #65 the collect path never even reaches repair in this state —
    verify_manifest_against_raw rejects the manifest before the results are
    fetched. The hash check inside _repair_unusable_results is kept as defence in
    depth (it guards direct callers), and this test now pins the outer guarantee:
    a revised raw costs zero synchronous calls.
    """
    import json as J
    pending_dir, raw_dir = _pending_with_truncated_result(fake_client, tmp_path)
    path = os.path.join(pending_dir, "2026-05-14.json")
    sc = bs.load_sidecar(path)
    sc["meetings"][0]["threads"][0]["input_hash"] = "sha256:stale"
    bs.save_sidecar(path, sc)
    fake_client.messages.create_text = J.dumps(_GOOD_BODY)
    b = fake_client.messages.batches
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert fake_client.messages.create_calls == []   # no re-issue attempted


def test_repair_skipped_when_too_many_results_unusable(fake_client, tmp_path):
    """Many failures at once means something systemic — don't hammer the sync
    API one request at a time."""
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    meeting = _meeting()
    n = summarize.REPAIR_LIMIT + 1
    meeting["speeches"] = [
        {"speechOrder": i, "speech": "a", "speaker": "X", "speakerGroup": "G",
         "speakerPosition": "P", "speechURL": "http://x"}
        for i in range(1, n + 1)
    ]
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [meeting]}, f, ensure_ascii=False)

    threads = []
    for i in range(1, n + 1):
        ti = {"topic": "T", "topicTag": "tag", "topicColor": "#111", "summary": "s",
              "speechOrders": [i]}
        req = summarize.build_summary_request(
            meeting, ti, [meeting["speeches"][i - 1]], f"s_abc_{i:02d}", "claude-x")
        threads.append({
            "custom_id": f"s_abc_{i:02d}", "thread_idx": i - 1, "thread_info": ti,
            "speechOrders": [i], "input_hash": bs.compute_input_hash(req["params"]),
        })
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"][0]["threads"] = threads
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)

    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [
        _ResultEntry(f"s_abc_{i:02d}", "succeeded", text="{trunc",
                     stop_reason="max_tokens")
        for i in range(1, n + 1)
    ]
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert fake_client.messages.create_calls == []          # no per-request repair
    assert b.created_requests                                # fell back to resubmit


# --- Resume-path verdict (#59) -----------------------------------------------
#
# A pending sidecar makes the daily workflow skip Summarize for that specific
# date (since #65, the skip is per-date, not per-run), so for that date
# collect_pending_batches() IS the run and is the only reporter for it. It used
# to answer with a bare bool and never asked systemic_failure()'s question at
# all — a resumed batch that came back fully rejected resubmitted quietly for
# days.

def _run_collect(fake_client, tmp_path, monkeypatch, sidecars,
                 results=None, batch_status="ended", existing_threads=0,
                 raw_present=True, sidecar_age_days=None):
    """Write sidecars + raw + existing threads, then run collect_pending_batches.

    ``results``: {custom_id: parsed_body_dict} for the batch's ONE result set
    (all sidecars here share date "2026-05-14" / batch "b1"). ``None`` means
    "don't touch results_by_id" (used for a still-running batch); ``{}`` means
    the batch ended but answered nothing usable for any custom_id.
    ``sidecar_age_days``: pins ``_utcnow_iso`` and backdates the sidecar's last
    ``submitted_at`` by this many days, mirroring the existing abandon-age tests.
    """
    from tests.conftest import _ResultEntry  # type: ignore
    import json as _json

    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    threads_dir = str(tmp_path / "threads")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(threads_dir, exist_ok=True)

    submitted_iso = None
    if sidecar_age_days is not None:
        now_iso = "2026-07-15T00:00:00Z"
        monkeypatch.setattr(summarize, "_utcnow_iso", lambda: now_iso)
        from datetime import datetime, timedelta, timezone
        now_dt = datetime(2026, 7, 15, tzinfo=timezone.utc)
        submitted_iso = (now_dt - timedelta(days=sidecar_age_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    b = fake_client.messages.batches
    for sidecar in sidecars:
        if submitted_iso is not None:
            sidecar["attempts"][-1]["submitted_at"] = submitted_iso
        bs.save_sidecar(os.path.join(pending_dir, f"{sidecar['date']}.json"), sidecar)
        batch_id = bs.current_batch_id(sidecar)
        b.statuses[batch_id] = batch_status
        if batch_status == "ended" and results is not None:
            b.results_by_id[batch_id] = [
                _ResultEntry(cid, "succeeded", text=_json.dumps(body))
                for cid, body in results.items()
            ]

    if raw_present and batch_status == "ended":
        with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w",
                  encoding="utf-8") as f:
            _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)

    if existing_threads:
        placeholder = [{"id": f"t{i}"} for i in range(existing_threads)]
        with open(os.path.join(threads_dir, "2026-05-14.json"), "w",
                  encoding="utf-8") as f:
            _json.dump(placeholder, f, ensure_ascii=False)

    return summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=threads_dir, raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )


def test_resume_reports_a_fully_rejected_batch_as_systemic(
        fake_client, tmp_path, monkeypatch):
    """#59: with a sidecar present the workflow skips Summarize entirely, so a
    resumed batch that comes back fully rejected published nothing and said
    nothing. Several consecutive mornings could go green that way."""
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          results={}, existing_threads=0)
    assert result["systemic_dates"] == ["2026-05-14"]
    assert result["suspect_dates"] == []
    assert result["hard_fail"] is False
    assert result["diagnostics"][0]["reason"] == "missing_result"


def test_resume_keeps_a_lone_failure_on_a_published_date_as_suspect(
        fake_client, tmp_path, monkeypatch):
    """The softener applies here too. A sidecar is created by any batch that
    outruns the poll budget, so it is routine — treating resume as exceptional
    would promote the same failure from suspect to systemic purely because the
    batch took longer than one run."""
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          results={}, existing_threads=3)
    assert result["systemic_dates"] == []
    assert result["suspect_dates"] == ["2026-05-14"]


def test_resume_says_nothing_while_the_batch_is_still_running(
        fake_client, tmp_path, monkeypatch):
    """An unfinished batch has answered nothing yet. Counting it would make the
    alarm fire on every slow morning."""
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          batch_status="in_progress", existing_threads=0)
    assert result["systemic_dates"] == []
    assert result["suspect_dates"] == []


def test_resume_denominator_ignores_meetings_with_no_summary_request():
    """A manifest meeting with threads: [] asked nothing of this run."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"].append({"meeting_id": "M2", "outcome": {}, "threads": []})
    assert summarize._resume_summary_attempted(sidecar) == 1


def test_resume_annotates_the_verdict_as_it_is_reached(
        fake_client, tmp_path, monkeypatch, capsys):
    """The annotation is the POINT of _record_resume_verdict, not a nicety.

    _annotate is a no-op unless GITHUB_ACTIONS is set, so without this test the
    entire annotate call could be deleted and every other test would still pass
    — while the one channel that survives a later sidecar's hard fail goes away.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _run_collect(fake_client, tmp_path, monkeypatch,
                 sidecars=[_sidecar_with_one_thread(_correct_hash())],
                 results={}, existing_threads=0)
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "2026-05-14" in errors[0]
    assert "missing_result" in errors[0]


def test_resume_annotates_nothing_unless_the_test_asks_for_it(
        fake_client, tmp_path, monkeypatch, capsys):
    """#67: these failures are staged, so on Actions they must not print a real
    annotation. Only a run with GITHUB_ACTIONS=true can turn this red."""
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          results={}, existing_threads=0)
    assert result["systemic_dates"] == ["2026-05-14"]
    assert "::error::" not in capsys.readouterr().out


@pytest.mark.parametrize("diagnostic, expected", [
    (summarize._diagnostic("raw_date_missing"),
     "could not produce threads: raw_date_missing (scope=date"),
    (summarize._diagnostic("missing_result", "M1", "s_abc_00"),
     "assembly failed: missing_result (scope=thread"),
])
def test_resume_says_assembly_failed_only_when_assembly_ran(
        monkeypatch, capsys, diagnostic, expected):
    """#67: a date with no raw never reaches assembly."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    summarize._record_resume_verdict("2026-05-14", 1, 0, diagnostic, [], [], [])
    out = capsys.readouterr().out
    assert expected in out
    assert out.count("assembly failed") == expected.count("assembly failed")


def test_resume_flags_a_finished_batch_whose_date_lost_its_raw(
        fake_client, tmp_path, monkeypatch):
    """The batch finished; the date's raw is gone but not yet old enough to be
    written off. Nothing can be assembled and the sidecar blocks Summarize for
    every date, so this stalls green for up to ABANDON_AGE_DAYS. That is the
    same failure #59 is about, arriving by a different door.

    Reported through held_dates since #65: nothing is wrong with the batch and
    nothing was resubmitted, so calling it a publication verdict would charge
    meetings that were never examined.
    """
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          raw_present=False, sidecar_age_days=2, existing_threads=0)
    assert result["held_dates"] == ["2026-05-14"]
    assert result["systemic_dates"] == []
    assert result["diagnostics"][0]["reason"] == "raw_date_missing"
    assert result["diagnostics"][0]["scope"] == "date"


def test_an_abandoned_sidecar_reds_the_run_without_blocking_the_publish(
        fake_client, tmp_path, monkeypatch, capsys):
    """T3 / #66. Past the abandon age the threads in that batch are gone for good
    — the one thing in this pipeline that cannot be undone. It used to be the ONE
    outcome that left the run green: days 1-30, while it was still fixable, were
    red; day 31, when it stopped being fixable, was a warning. The severity was
    upside down.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          raw_present=False, sidecar_age_days=40, existing_threads=0)
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert result["systemic_dates"] == []      # a different claim, different text
    assert result["held_dates"] == []
    assert result["hard_fail"] is False        # loud, but the publish continues
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "2026-05-14" in errors[0]
    # It must not overclaim: a sidecar can belong to a late meeting on a date
    # that already has published threads.
    assert "never be published" not in errors[0]
    assert "uncollected" in errors[0]


# --- Held sidecars must also expire (#69) ------------------------------------
#
# #66 established the principle: once a batch is provably unrecoverable, record
# the loss and clear the sidecar. The check that applied it lived inside the
# raw-missing branch, which three held regimes never reach — they return before
# the poll. A sidecar held for one of those reasons therefore never entered
# abandoned_dates, never got deleted, and reded every morning forever while the
# thing it was protecting had already expired.
#
# The age is measured from the LAST attempt, so a sidecar that is still being
# resubmitted keeps resetting it (test_a_resubmitted_sidecar_is_not_abandoned...
# below pins that). Only a sidecar that stopped moving can age into this gate,
# which is exactly the held population.

def test_a_retry_exhausted_sidecar_is_abandoned_once_it_is_provably_unrecoverable(
        fake_client, tmp_path, monkeypatch, capsys):
    """#69 path 1. retry_count == 3 returns before the poll, so is_abandonable
    was never consulted for the population most likely to sit there for months.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = bs.HARD_FAIL_RETRIES
    result = _run_collect(fake_client, tmp_path, monkeypatch, sidecars=[sidecar],
                          raw_present=False, sidecar_age_days=40)
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert result["held_dates"] == []          # no longer a decision request
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1                    # ...and exactly one, not two
    assert "retry_exhausted" in errors[0]      # why it stopped moving is on the record


def test_a_stale_schema_sidecar_is_abandoned_once_it_is_provably_unrecoverable(
        fake_client, tmp_path, monkeypatch):
    """#69 path 2. The schema check runs first and returns, so the same hole.

    The gate must therefore not depend on any field a stale-schema sidecar is
    not guaranteed to carry — only on the attempt timestamp.
    """
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["schema_version"] = bs.SCHEMA_VERSION - 1
    result = _run_collect(fake_client, tmp_path, monkeypatch, sidecars=[sidecar],
                          raw_present=False, sidecar_age_days=40)
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert result["held_dates"] == []
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_a_terminally_failed_sidecar_that_cannot_rebuild_is_abandoned_when_old(
        fake_client, tmp_path, monkeypatch):
    """#69 path 3. canceled/expired + no raw to rebuild from returns held before
    raw is ever loaded, so it too never reached the abandon check."""
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          batch_status="canceled", raw_present=False,
                          sidecar_age_days=40)
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert result["held_dates"] == []
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_a_resubmitted_sidecar_is_not_abandoned_however_old_its_first_attempt_is(
        fake_client, tmp_path, monkeypatch):
    """The gate must key off the CURRENT attempt, not the sidecar's birthday.

    A batch resubmitted yesterday has fresh results and a date that was inside
    the fetch window when it was rebuilt, so nothing about it is unrecoverable —
    abandoning it would delete a live batch. This is what makes a single
    top-of-loop age gate safe for every regime.
    """
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["attempts"].insert(0, {"batch_id": "b0",
                                   "submitted_at": "2026-01-01T00:00:00Z",
                                   "terminal_status": "expired",
                                   "terminal_at": "2026-01-02T00:00:00Z"})
    result = _run_collect(fake_client, tmp_path, monkeypatch, sidecars=[sidecar],
                          raw_present=False, sidecar_age_days=1)
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_a_sidecar_whose_age_cannot_be_computed_is_held_not_abandoned(
        fake_client, tmp_path, monkeypatch):
    """Fail closed on the one input the gate needs.

    The gate now runs before the schema check, i.e. on sidecars whose shape is
    explicitly not guaranteed. Abandoning deletes data, so an unreadable
    timestamp must mean "cannot prove it is unrecoverable" — hold. Raising
    instead would abort Collect under set -e and take the whole morning's
    publish down, which is the failure mode #65 removed.
    """
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)                          # empty — no raw for any date

    unparseable = _sidecar_with_one_thread(_correct_hash())
    unparseable["attempts"][-1]["submitted_at"] = "not-a-timestamp"
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), unparseable)
    fake_client.messages.batches.statuses["b1"] = "ended"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))


def test_an_over_age_sidecar_whose_raw_is_back_on_disk_is_not_abandoned(
        fake_client, tmp_path, monkeypatch):
    """The abandon gate must OBSERVE raw's absence, never infer it from age.

    Widening ``lookback_days`` (a workflow_dispatch input accepting up to 365) is
    precisely how a human rescues a held sidecar: that run re-fetches the raw and
    then runs Collect in the SAME job. Deriving "raw is out of the window" from
    the age alone deletes the sidecar the rescue was for, moments after restoring
    what it needed — turning a recoverable batch into the permanent loss the hold
    was preventing, since the next scheduled run is back to lookback 30.

    Being past the abandon age still means the results are gone, so this is not
    collectable as it stands — it is a human decision, i.e. held.
    """
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = bs.HARD_FAIL_RETRIES
    result = _run_collect(fake_client, tmp_path, monkeypatch, sidecars=[sidecar],
                          raw_present=True, sidecar_age_days=40)
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_abandoning_survives_a_sidecar_whose_attempt_has_no_batch_id(
        fake_client, tmp_path, monkeypatch):
    """The gate runs before the schema check, so the abandon record is built from
    fields that are not guaranteed. Only the timestamp is required (age_days_or_
    none proves it); a missing ``batch_id`` must degrade the annotation, not
    raise — a crash here aborts Collect under set -e and takes the morning's
    publish down over a string nothing branches on."""
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)                          # empty — no raw for any date

    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["attempts"][-1] = {"submitted_at": "2026-06-01T00:00:00Z"}
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert not os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))


def _collect_over_age(fake_client, tmp_path, monkeypatch, sidecar,
                      raw_files=None, filename="2026-05-14.json"):
    """Run Collect with the clock pinned 40 days past the sidecar's attempt.

    Takes raw as {filename: payload} so a test can put raw on disk for a
    DIFFERENT date or source than the manifest's — the cases the abandon gate
    has to tell apart from "no raw at all".
    """
    import json as _json
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir, exist_ok=True)
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    sidecar["attempts"][-1]["submitted_at"] = "2026-06-05T00:00:00Z"   # 40d
    bs.save_sidecar(os.path.join(pending_dir, filename), sidecar)
    for name, payload in (raw_files or {}).items():
        with open(os.path.join(raw_dir, name), "w", encoding="utf-8") as f:
            f.write(payload if isinstance(payload, str)
                    else _json.dumps(payload, ensure_ascii=False))
    return summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )


def test_the_abandon_gate_locates_raw_by_filename_not_by_a_corrupted_date_field(
        fake_client, tmp_path, monkeypatch):
    """A ``date`` field that disagrees with the filename is corruption, not a
    second opinion. Trusting it looks for raw under the wrong date, finds none,
    and deletes a sidecar whose raw is on disk — the exact loss the raw check
    exists to prevent. Sidecars are always written to "{date}.json", so the
    filename is authoritative and a disagreement means hold."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["date"] = "2020-01-01"                       # wrong, but non-empty
    result = _collect_over_age(
        fake_client, tmp_path, monkeypatch, sidecar,
        raw_files={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    assert result["abandoned_dates"] == []
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_unreadable_raw_is_not_treated_as_absent_raw_and_never_crashes_collect(
        fake_client, tmp_path, monkeypatch, caplog):
    """The gate now parses raw BEFORE the schema and retry checks, so a corrupt
    raw file reaches code paths that used to return first. It must neither raise
    (a raise aborts Collect under set -e and takes the publish down, #65) nor
    read as "no raw" — an unparseable file does not establish absence.

    Scope note: this pins the GATE only. The post-poll ``_load_meetings_for_date``
    call has always been unguarded, so an ended batch plus corrupt raw can still
    crash Collect; that is pre-existing and tracked separately (#72), not
    something the gate should paper over from the top of the loop.

    Three shapes, because only one of them is a syntax error: valid JSON whose
    top level is a list, or whose ``meetings`` hold non-objects, reaches
    ``.get()``/iteration and raises AttributeError/TypeError instead. Asserting
    "not deleted" alone would pass even if the gate never ran, so each case also
    asserts the keep-REASON the gate logged.
    """
    for name, payload in (
            ("syntax", "{not json at all"),
            ("top-level-list", "[1, 2, 3]"),
            ("meetings-not-objects", '{"meetings": ["nope"]}'),
    ):
        sub = tmp_path / name
        os.makedirs(str(sub))
        caplog.clear()
        result = _collect_over_age(
            fake_client, sub, monkeypatch,
            _sidecar_with_one_thread(_correct_hash()),
            raw_files={"ndl-2026-05-14.json": payload})
        assert result["abandoned_dates"] == [], name
        assert os.path.exists(str(sub / "pending" / "2026-05-14.json")), name
        assert "unreadable" in caplog.text, name   # the gate ran and kept it


def test_a_dateless_sidecar_is_judged_by_where_its_meetings_are_not_by_its_name(
        fake_client, tmp_path, monkeypatch, capsys):
    """With no ``date`` field the filename is a convention, not evidence — a
    rename or a stray copy makes it a guess, and a guess must not authorize a
    delete. Ask the question that needs no date instead: is any of this batch's
    raw on disk anywhere? Both directions are pinned, because answering only the
    safe one would reopen #69's unbounded hold for this shape.

    A kept one is HELD, never passed downstream: the poll, the rebuild, the
    assembly and the retry-threshold branch all index sidecar["date"], so
    letting it through would only move the crash a few lines down.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    kept = _sidecar_with_one_thread(_correct_hash())
    del kept["date"]
    result = _collect_over_age(
        fake_client, tmp_path / "kept", monkeypatch, kept,
        # Raw under a DIFFERENT date, i.e. exactly where the filename says not
        # to look, but holding this batch's meeting.
        raw_files={"ndl-2026-05-20.json": {"meetings": [_meeting()]}},
        filename="2026-05-14.json")
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(str(tmp_path / "kept" / "pending" / "2026-05-14.json"))
    capsys.readouterr()

    lost = _sidecar_with_one_thread(_correct_hash())
    del lost["date"]
    result = _collect_over_age(
        fake_client, tmp_path / "lost", monkeypatch, lost,
        raw_files={"ndl-2026-05-20.json": {
            "meetings": [dict(_meeting(), meetingId="SOMETHING-ELSE")]}},
        filename="2026-05-14.json")
    assert result["abandoned_dates"] == ["2026-05-14"]
    # ...and the date it reports must be labelled as the guess it is, or an
    # operator re-summarizes a date this batch may never have covered.
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "UNVERIFIED" in errors[0]


def test_a_non_string_date_never_reaches_the_step_outputs(
        fake_client, tmp_path, monkeypatch):
    """Truthiness is not a type check, and this is where that bites.

    A hand-edited ``date`` holding a list is truthy, so an "own date, else the
    filename" fallback written with ``or`` passes it straight through into
    held_dates — where _set_outputs sorts and joins the list and raises
    TypeError, aborting Collect under set -e and taking the publish down. Both
    branches that report a not-guaranteed shape are pinned: stale-schema (which
    runs first, so the no-date guard never sees it) and the guard itself.
    """
    for label, mutate in (
            ("stale-schema", lambda sc: sc.update(
                {"schema_version": bs.SCHEMA_VERSION - 1, "date": ["nope"]})),
            ("current-schema", lambda sc: sc.update({"date": ["nope"]})),
    ):
        sub = tmp_path / label
        os.makedirs(str(sub))
        sidecar = _sidecar_with_one_thread(_correct_hash())
        mutate(sidecar)
        result = _collect_over_age(fake_client, sub, monkeypatch, sidecar)
        assert result["held_dates"] == ["2026-05-14"], label
        # The consumer that actually breaks on a non-string: it sorts and joins.
        monkeypatch.setenv("GITHUB_OUTPUT", str(sub / "out.txt"))
        summarize._write_github_output(held_dates=result["held_dates"])


def test_a_dateless_sidecar_records_the_state_it_declares(
        fake_client, tmp_path, monkeypatch):
    """`sidecar_has_no_date` is BLOCKED, so the marker has to be written.

    Declaring a regime without persisting it means check_stuck_batches.py reads
    the sidecar as "in flight, retries 0" — an untried, transient jam, i.e. the
    opposite of the truth — and a later abandon record says no reason was ever
    recorded for a sidecar whose reason is precisely known.
    """
    sidecar = _sidecar_with_one_thread(_correct_hash())
    del sidecar["date"]
    _collect_over_age(fake_client, tmp_path, monkeypatch, sidecar,
                      raw_files={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    kept = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert kept["blocked"]["reason"] == "sidecar_has_no_date"
    assert summarize._why_a_sidecar_stopped_moving(kept) == "sidecar_has_no_date"


def test_an_unhashable_manifest_meeting_id_does_not_crash_the_gate(
        fake_client, tmp_path, monkeypatch):
    """The gate reads the manifest before the schema check, so a hand-edited
    ``meeting_id`` of the wrong type reaches it. ``set.add`` on a list raises
    TypeError, which under set -e would take the morning's publish down."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"][0]["meeting_id"] = ["M1"]
    result = _collect_over_age(
        fake_client, tmp_path, monkeypatch, sidecar,
        raw_files={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    assert result["abandoned_dates"] == []
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_raw_from_another_source_for_the_same_date_is_not_a_rebuild(
        fake_client, tmp_path, monkeypatch):
    """Raw for the DATE is not raw for this batch. A kantei file for a date whose
    manifest covers NDL meetings leaves nothing to rebuild, so keeping the
    sidecar would reopen #69's unbounded hold through a new door."""
    result = _collect_over_age(
        fake_client, tmp_path, monkeypatch,
        _sidecar_with_one_thread(_correct_hash()),
        raw_files={"kantei-2026-05-14.json": {
            "meetings": [dict(_meeting(), meetingId="OTHER")]}})
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_an_unreadable_manifest_with_raw_present_is_held_not_deleted(
        fake_client, tmp_path, monkeypatch):
    """With raw on disk and no readable manifest, what a rebuild needs is unknown
    — and unknown must never authorize the one irreversible act here."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"] = "not-a-list"
    result = _collect_over_age(
        fake_client, tmp_path, monkeypatch, sidecar,
        raw_files={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    assert result["abandoned_dates"] == []
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_a_hold_held_sidecar_does_not_get_a_made_up_abandon_reason(
        fake_client, tmp_path, monkeypatch, capsys):
    """The HOLD regimes deliberately leave no ``blocked`` marker, so they are the
    largest population reaching the reason fallback. It must not assert a cause
    it never observed ("never collected" told an operator Collect had not run)."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          raw_present=False, sidecar_age_days=40)
    assert result["abandoned_dates"] == ["2026-05-14"]
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "no reason was recorded" in errors[0]
    assert "never collected" not in errors[0]
    # And the raw half is now stated as observed, not as an inference.
    assert "checked this run" in errors[0]


def test_resume_reports_both_observations_when_fully_rejected(
        fake_client, tmp_path, monkeypatch, capsys):
    """#59 finding 1: a resumed batch that comes back fully rejected must say
    BOTH "the API answered nothing usable" (trigger 1) AND "assembly failed"
    (trigger 2) — they are not exclusive (design §3.1 / §3.8), and reporting
    only the assembly side points an operator at the sidecar/raw instead of
    the 400 that actually happened. The date must still land in
    ``systemic_dates`` exactly once, not once per trigger.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          results={}, existing_threads=0)
    assert result["systemic_dates"] == ["2026-05-14"]
    assert result["suspect_dates"] == []
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "produced no usable summary" in errors[0]
    assert "assembly failed: missing_result" in errors[0]


def test_a_hash_mismatch_is_reported_as_held_not_as_a_publication_verdict(
        fake_client, tmp_path, monkeypatch, capsys):
    """Was: "omits the rejection line when results are usable but the hash
    mismatches". The distinction it protected still matters — a raw-side problem
    must not be reported as an API rejection — but since #65 the whole date
    leaves through held_dates instead of systemic_dates, and the results are
    never fetched, so there is no rejection evidence to omit in the first place.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread("sha256:deadbeef")],
                          results={"s_abc_00": {"speeches": [], "commitments": []}},
                          existing_threads=0)
    assert result["held_dates"] == ["2026-05-14"]
    assert result["systemic_dates"] == []
    assert result["suspect_dates"] == []
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "hash_mismatch" in errors[0]
    assert "produced no usable summary" not in errors[0]


def test_verification_happens_before_results_are_fetched(fake_client, tmp_path):
    """#65 の時限爆弾。

    Batch results expire ~29 days after submission. If the hash check runs after
    the fetch, then on the morning the results expire the observed reason stops
    being ``hash_mismatch`` and becomes ``results_expired`` — which is legitimately
    retryable — so a full batch is resubmitted and billed, fails identically the
    next morning, and the cycle repeats until the retry threshold. #65 would go
    from "dies in three days" to "dies in ninety", which is worse: it arrives
    after everyone has forgotten.

    Both conditions hold here: raw changed AND results expired. What this task
    can pin is the OBSERVATION — the reason recorded must be hash_mismatch, not
    results_expired, which is only possible if verification ran first. The
    consequence ("...and therefore nothing is submitted") is now in place and is
    pinned by test_an_expired_batch_whose_raw_also_changed_submits_nothing,
    which exercises this exact two-condition state end to end.
    """
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)

    sidecar = _sidecar_with_one_thread("sha256:stale")   # raw/prompt changed
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    b.expired_results.add("b1")          # ...and the results are gone too
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )

    assert result["diagnostics"][0]["reason"] == "hash_mismatch", (
        "a hash mismatch must be observed BEFORE the expired results are; once "
        "the fetch raises first, the same broken sidecar reports the retryable "
        "results_expired instead and gets billed for a doomed resubmit"
    )


def test_verify_manifest_against_raw_returns_none_when_everything_matches():
    sidecar = _sidecar_with_one_thread(_correct_hash())
    assert summarize.verify_manifest_against_raw(sidecar, {"M1": _meeting()}) is None


def test_verify_manifest_against_raw_names_the_first_problem():
    sidecar = _sidecar_with_one_thread("sha256:stale")
    diag = summarize.verify_manifest_against_raw(sidecar, {"M1": _meeting()})
    assert diag["reason"] == "hash_mismatch"
    assert diag["meeting_id"] == "M1"
    assert diag["custom_id"] == "s_abc_00"


def test_verify_manifest_against_raw_reports_a_missing_meeting():
    sidecar = _sidecar_with_one_thread(_correct_hash())
    diag = summarize.verify_manifest_against_raw(sidecar, {})
    assert diag["reason"] == "raw_missing"
    assert diag["scope"] == "meeting"


def test_hash_mismatch_is_held_and_costs_nothing(fake_client, tmp_path, monkeypatch, capsys):
    """T1 — the whole point of #65. A resubmit built from the same raw that just
    failed verification fails identically, so it must not happen at all: no
    batch, no retry slot, no repair call. The date still reds the run, through
    held_dates rather than systemic_dates."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    sidecar = _sidecar_with_one_thread("sha256:stale")
    usable = {"s_abc_00": {"speeches": [{"speechOrder": 1, "tension": "確認",
              "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
              "commitments": []}}
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[sidecar], results=usable, existing_threads=3)

    assert fake_client.messages.batches.created_requests == []   # no resubmit
    assert fake_client.messages.create_calls == []               # no repair
    assert result["held_dates"] == ["2026-05-14"]
    # Held is its own axis. Reusing the systemic/suspect verdict would drop a
    # 1-of-1 failure on an already-published date to a WARNING (see
    # publication_blocked_verdict), i.e. exactly not-red, and would also let two
    # held dates trip the workflow's SUSPECT_N >= 2 threshold with the wrong text.
    assert result["systemic_dates"] == []
    assert result["suspect_dates"] == []
    assert result["hard_fail"] is False

    kept = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert kept is not None
    assert kept["retry_count"] == 0
    assert len(kept["attempts"]) == 1
    assert kept["blocked"]["reason"] == "hash_mismatch"
    assert kept["blocked"]["custom_id"] == "s_abc_00"

    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "hash_mismatch" in errors[0]
    assert "not resubmitted" in errors[0].lower()


def test_missing_result_still_resubmits(fake_client, tmp_path, monkeypatch):
    """T2 — the other side of T1. If this ever goes green while T1 does too, the
    policy has collapsed into "never resubmit", which loses recoverable dates."""
    b = fake_client.messages.batches
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[_sidecar_with_one_thread(_correct_hash())],
                          results={}, existing_threads=0)
    assert len(b.created_requests) == 1
    assert result["held_dates"] == []
    sc = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert sc["retry_count"] == 1


def test_an_expired_batch_whose_raw_also_changed_submits_nothing(fake_client, tmp_path):
    """T1b's consequence half, now that the policy exists. This is the exact
    2-condition state that made #65 survive its own fix: on day 29 the fetch
    would raise first, the reason would become results_expired, and a doomed
    rebuild would be billed. Verification runs first (Task 2) AND the reason is
    BLOCKED (Task 3) — either one alone leaves the hole open."""
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread("sha256:stale"))
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    b.expired_results.add("b1")
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert b.created_requests == []
    assert result["held_dates"] == ["2026-05-14"]
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc["retry_count"] == 0


def test_a_manifest_meeting_absent_from_raw_holds(fake_client, tmp_path, monkeypatch):
    """T2b, meeting scope. raw_missing is the only meeting-scoped HOLD that
    reaches the policy, and neither the speech_gap nor the raw_date_missing test
    exercises it — wire it to RESUBMIT by mistake and both of those stay green."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"][0]["meeting_id"] = "M2"      # raw on disk only has M1
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[sidecar], results={}, existing_threads=0)
    assert fake_client.messages.batches.created_requests == []
    assert result["held_dates"] == ["2026-05-14"]
    assert result["diagnostics"][0]["reason"] == "raw_missing"
    sc = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert sc["retry_count"] == 0


def test_a_speech_order_gap_holds_without_spending_a_retry(fake_client, tmp_path, monkeypatch):
    """T2b — speech_gap is policy HOLD, so _apply_failure_policy returns "held"
    at the policy check and never reaches the rebuild-then-count code below it.
    This does NOT exercise the record_terminal/rebuild ordering — see
    test_a_canceled_batch_with_no_raw_holds_without_spending_a_retry for the
    RESUBMIT-reason path that actually reaches that code and pins the order."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"][0]["threads"][0]["speechOrders"] = [1, 99]   # 99 not in raw
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[sidecar], results={}, existing_threads=0)
    assert fake_client.messages.batches.created_requests == []
    assert result["held_dates"] == ["2026-05-14"]
    sc = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert sc["retry_count"] == 0
    # HOLD does not mark the sidecar: nothing is wrong with it, the raw is just
    # not here yet.
    assert "blocked" not in sc


def test_a_second_blocked_morning_does_not_commit_an_unchanged_sidecar(
        fake_client, tmp_path, monkeypatch):
    """T9 — _git_commit_sidecar turns a no-op `git commit` (exit 1) into
    "::error:: the in-flight batch will be orphaned". Committing an unchanged
    file every morning would fire that false alarm forever."""
    commits = []
    monkeypatch.setattr(summarize, "_git_commit_sidecar",
                        lambda path, date_str: commits.append(date_str))
    sidecar = _sidecar_with_one_thread("sha256:stale")
    sidecar["blocked"] = {"reason": "hash_mismatch", "since": "2026-08-01T00:00:00Z",
                          "meeting_id": "M1", "custom_id": "s_abc_00"}
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    fake_client.messages.batches.statuses["b1"] = "ended"

    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=True,
    )
    assert commits == []


def test_retry_exhaustion_is_reported_as_itself_not_as_a_raw_problem(
        fake_client, tmp_path, monkeypatch, capsys):
    """Review round 1, [Critical] 1. The recursive escalation inside
    _apply_failure_policy changes the reason to retry_exhausted, but the
    original call had already passed the OLD diagnostic (e.g. missing_result)
    down to it. If the caller reports that stale diagnostic instead of the
    escalated one, _record_held_sidecar's RESUBMIT-policy branch fires and
    claims "the requests could not be rebuilt from the raw on disk this run" —
    which is false: raw was present and the rebuild succeeded three times. What
    actually happened is the retry budget ran out, and that must be the text
    an operator reads.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = 2   # one more failed resubmit hits the threshold
    result = _run_collect(fake_client, tmp_path, monkeypatch,
                          sidecars=[sidecar], results={}, existing_threads=0)
    assert result["held_dates"] == ["2026-05-14"]
    sc = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert sc["blocked"]["reason"] == "retry_exhausted"

    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "three resubmits have failed" in errors[0]
    assert "could not be rebuilt from the raw" not in errors[0]


def test_a_canceled_batch_with_no_raw_holds_without_spending_a_retry(
        fake_client, tmp_path, monkeypatch):
    """Review round 1, [Important] 2. canceled is policy RESUBMIT, so this is
    the path that reaches the rebuild code (unlike speech_gap/raw_missing/
    raw_date_missing, which are policy HOLD and return before ever touching
    it).

    This does NOT pin the order of record_terminal against the rebuild by
    itself: the rebuild-None branch never calls save_sidecar, so whatever
    record_terminal does lives only in the in-memory dict this test cannot see
    — reordering it here leaves no trace in the file this test reads back, and
    the assertion below stays green either way. See
    test_apply_failure_policy_does_not_count_a_retry_it_never_sent for the
    in-memory assertion that actually pins the order.

    What THIS test does pin: a held morning must not persist a bumped
    retry_count. If someone reintroduces the pre-#65 `save_sidecar` call
    inside the rebuild-None branch, this test catches that regression even
    though it can't see the order.
    """
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)   # empty: no ndl-2026-05-14.json
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread(_correct_hash()))
    fake_client.messages.batches.statuses["b1"] = "canceled"
    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["held_dates"] == ["2026-05-14"]
    assert fake_client.messages.batches.created_requests == []
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc["retry_count"] == 0


def test_apply_failure_policy_does_not_count_a_retry_it_never_sent(
        fake_client, tmp_path):
    """Pins the ORDER inside the RESUBMIT branch, which no end-to-end test can
    see: the held path deliberately does not save, so moving record_terminal
    back in front of the rebuild leaves no trace on disk. Assert the in-memory
    sidecar instead — record_terminal mutates the dict this test still holds.

    Why it matters: the terminal-status branch runs before raw is loaded, so a
    canceled batch on a morning with no raw takes this path. Counting first
    means three such mornings retire a healthy batch to retry_exhausted having
    submitted nothing.
    """
    sidecar = _sidecar_with_one_thread(_correct_hash())
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir)                      # empty: rebuild will fail
    outcome, _diag = summarize._apply_failure_policy(
        fake_client, sidecar, str(tmp_path / "sc.json"), "canceled", None,
        raw_dir, "claude-x", ci_commit=False,
    )
    assert outcome == "held"
    assert sidecar["retry_count"] == 0, (
        "record_terminal ran before the rebuild was known to be possible"
    )
    assert sidecar["attempts"][-1]["terminal_status"] is None
    assert fake_client.messages.batches.created_requests == []


# --- Corrupt raw must not take the morning down (#72) -------------------------
#
# The abandon gate reads raw behind _RAW_READ_ERRORS because a read that decides
# a DELETION must not raise. The two call sites on the main path never got the
# same treatment: they call _load_meetings_for_date bare, and json.load on a
# truncated data/raw file aborts Collect under `set -e` — the publish-stopping
# amplification #65 removed, arriving through the reader instead of the regime.
#
# HOLD, not BLOCKED: data/raw is gitignored and re-fetched every run, so a
# corrupt file there is very likely gone tomorrow. Nothing is resubmitted and no
# retry is spent, and the sidecar stays rescuable.

def _write_corrupt_raw(raw_dir, date_str="2026-05-14"):
    os.makedirs(raw_dir, exist_ok=True)
    with open(os.path.join(raw_dir, f"ndl-{date_str}.json"), "w",
              encoding="utf-8") as f:
        f.write('{"meetings": [{"meetingId": "M1",')      # truncated mid-write


def test_corrupt_raw_holds_the_date_instead_of_crashing_collect(
        fake_client, tmp_path, capsys, monkeypatch):
    """The ended-batch path: raw is read before results are fetched."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    _write_corrupt_raw(raw_dir)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread(_correct_hash()))
    fake_client.messages.batches.statuses["b1"] = "ended"

    result = summarize.collect_pending_batches(   # must not raise
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["held_dates"] == ["2026-05-14"]
    assert result["diagnostics"][0]["reason"] == "raw_unreadable"
    assert os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))
    assert fake_client.messages.batches.created_requests == []   # no resubmit
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    # The file is what a human has to look at, so name it — "raw is unreadable"
    # over a directory of 30 days' files is not an instruction.
    assert any("ndl-2026-05-14.json" in ln for ln in errors), errors


def test_corrupt_raw_on_the_rebuild_path_holds_without_spending_a_retry(
        fake_client, tmp_path, monkeypatch):
    """The terminal-status path reaches _load_meetings_for_date inside
    _apply_failure_policy instead, before it can rebuild anything."""
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    _write_corrupt_raw(raw_dir)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread(_correct_hash()))
    fake_client.messages.batches.statuses["b1"] = "canceled"

    result = summarize.collect_pending_batches(   # must not raise
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["held_dates"] == ["2026-05-14"]
    assert fake_client.messages.batches.created_requests == []
    sc = bs.load_sidecar(os.path.join(pending_dir, "2026-05-14.json"))
    assert sc["retry_count"] == 0, "a broken local file must not burn a retry"


def test_the_rebuild_path_names_the_broken_file_too(
        fake_client, tmp_path, capsys, monkeypatch):
    """The asymmetry this guards against is invisible in the happy path.

    The ended-batch call site passes the filename detail as an argument; the
    terminal-status one returns through _apply_failure_policy, whose four
    callers forward `eff_diag` and nothing else. Carry the detail only by
    argument and this path prints "raw is unreadable" over a directory holding
    30 days of files from four adapters — the same annotation, minus the only
    part an operator can act on.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    _write_corrupt_raw(raw_dir)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread(_correct_hash()))
    fake_client.messages.batches.statuses["b1"] = "expired"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["held_dates"] == ["2026-05-14"]
    assert result["diagnostics"][0]["reason"] == "raw_unreadable"
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert any("ndl-2026-05-14.json" in ln for ln in errors), errors


def test_corrupt_raw_is_held_not_treated_as_absent_raw(
        fake_client, tmp_path, monkeypatch):
    """The distinction that decides whether data survives.

    'No raw' and 'unreadable raw' both produce no meetings, so the cheap fix is
    to let the corrupt file fall into the raw_date_missing branch. That branch
    feeds the abandon gate's "nothing left to rebuild from" — so a truncated
    file on an over-age sidecar would report absence that was never established
    and delete a batch whose raw is sitting right there.
    """
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    _write_corrupt_raw(raw_dir)
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["attempts"][-1]["submitted_at"] = "2026-06-01T00:00:00Z"   # ~44d
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    fake_client.messages.batches.statuses["b1"] = "ended"

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))


# --- The last unguarded reader on the resume path (#74) -----------------------

def test_a_corrupt_threads_file_holds_the_batch_instead_of_losing_it(
        fake_client, tmp_path, monkeypatch, capsys):
    """Collect assembles threads, then appends them to the date's file — which
    it must READ first, and which is the only copy of that date's published
    work. Three ways to answer a read failure here, and only one keeps
    everything:

    * raise → Collect dies under `set -e`, every date's publish stops (#72's
      failure mode, one function further along);
    * append to `[]` → the date is republished without the threads it held;
    * hold → the sidecar is not deleted, so the SAME results are re-collected on
      a later run (they live ~29 days), and nothing is lost once a human
      restores the file.

    The order this depends on already existed: the delete comes after the
    append, so failing the append keeps the batch. Do not "tidy" the delete
    earlier.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    threads_dir = tmp_path / "threads"
    threads_dir.mkdir()
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    corrupt = threads_dir / "2026-05-14.json"
    corrupt.write_text('[{"id": "t_20260514_abcdef_01",', encoding="utf-8")
    before = corrupt.read_text(encoding="utf-8")

    sidecar = _sidecar_with_one_thread(_correct_hash())
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [_ResultEntry("s_abc_00", "succeeded", text=_json.dumps(
        {"speeches": [{"speechOrder": 1, "tension": "確認",
                       "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
         "commitments": []}))]

    result = summarize.collect_pending_batches(   # must not raise
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(threads_dir), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["held_dates"] == ["2026-05-14"]
    assert result["diagnostics"][0]["reason"] == "threads_file_unreadable"
    assert corrupt.read_text(encoding="utf-8") == before, "the only copy was rewritten"
    assert os.path.exists(os.path.join(pending_dir, "2026-05-14.json")), (
        "the sidecar was deleted, so the assembled threads can never be recovered")
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert any("2026-05-14.json" in ln for ln in errors), errors


def test_a_threads_file_of_the_wrong_shape_is_held_like_an_unparseable_one(
        fake_client, tmp_path, monkeypatch, capsys):
    """The variant a parse guard alone misses, and the worse one to miss: a
    dict parses, so `existing.extend(threads)` never raises — it appends the
    KEYS of whatever that file held and writes the result back as this date's
    published threads. Corrupting the only copy beats refusing to read it.
    """
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    threads_dir = tmp_path / "threads"
    threads_dir.mkdir()
    os.makedirs(raw_dir)
    import json as _json
    with open(os.path.join(raw_dir, "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    wrong = threads_dir / "2026-05-14.json"
    with open(wrong, "w", encoding="utf-8") as f:
        _json.dump({"threads": [{"id": "t_20260514_abcdef_01"}]}, f)
    before = wrong.read_text(encoding="utf-8")

    sidecar = _sidecar_with_one_thread(_correct_hash())
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"), sidecar)
    b = fake_client.messages.batches
    b.statuses["b1"] = "ended"
    from tests.conftest import _ResultEntry  # type: ignore
    b.results_by_id["b1"] = [_ResultEntry("s_abc_00", "succeeded", text=_json.dumps(
        {"speeches": [{"speechOrder": 1, "tension": "確認",
                       "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
         "commitments": []}))]

    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(threads_dir), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False,
    )
    assert result["held_dates"] == ["2026-05-14"]
    assert result["diagnostics"][0]["reason"] == "threads_file_unreadable"
    assert wrong.read_text(encoding="utf-8") == before, "the only copy was rewritten"
    assert os.path.exists(os.path.join(pending_dir, "2026-05-14.json"))


# --- Re-fetch raw before writing a sidecar off (#78) -------------------------
#
# #69 abandons an over-age sidecar only on OBSERVED raw absence. But with the
# default 30-day lookback, raw for an over-age date is never on disk, so the
# observation was "nobody fetched it", not "it is gone". The gate now re-fetches
# that one date (only for a sidecar it was about to delete) and judges what is
# on disk AFTER the fetch. The fetcher is injected so these tests never reach
# NDL / kantei / cao.go.jp.

class _FakeRefetch:
    """Records calls; on call, writes ``payloads`` into raw_dir and returns
    ``answer`` (None = fetched fine, str = why the fetch failed)."""

    def __init__(self, payloads=None, answer=None):
        self.payloads = payloads or {}
        self.answer = answer
        self.calls = []

    def __call__(self, date_str, raw_dir, meeting_ids, deadline=None):
        import json as _json
        self.calls.append((date_str, raw_dir, set(meeting_ids)))
        self.deadlines = getattr(self, "deadlines", []) + [deadline]
        for name, payload in self.payloads.items():
            with open(os.path.join(raw_dir, name), "w", encoding="utf-8") as f:
                _json.dump(payload, f, ensure_ascii=False)
        return self.answer


def _collect_over_age_with_refetch(fake_client, tmp_path, monkeypatch, sidecar,
                                   refetch, raw_files=None,
                                   filename="2026-05-14.json"):
    """_collect_over_age, plus the injected re-fetcher."""
    import json as _json
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir, exist_ok=True)
    monkeypatch.setattr(summarize, "_utcnow_iso", lambda: "2026-07-15T00:00:00Z")
    sidecar["attempts"][-1]["submitted_at"] = "2026-06-05T00:00:00Z"   # 40d
    bs.save_sidecar(os.path.join(pending_dir, filename), sidecar)
    for name, payload in (raw_files or {}).items():
        with open(os.path.join(raw_dir, name), "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False)
    return summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False, refetch_raw=refetch,
    )


def test_an_over_age_sidecar_is_refetched_before_it_is_written_off(
        fake_client, tmp_path, monkeypatch):
    """The point of #78. Raw for an over-age date is outside the default window,
    so "not on disk" only meant "not fetched". Re-fetching the date brings the
    manifest's meeting back, so the batch is rebuildable and must be KEPT —
    judged on what is on disk after the fetch, never before it."""
    sidecar = _sidecar_with_one_thread(_correct_hash())   # b1 still in_progress
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_over_age_with_refetch(fake_client, tmp_path, monkeypatch,
                                            sidecar, refetch)
    assert refetch.calls == [("2026-05-14", str(tmp_path / "raw"), {"M1"})]
    assert result["abandoned_dates"] == []
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_a_refetch_that_still_finds_none_of_its_meetings_is_still_lost(
        fake_client, tmp_path, monkeypatch, capsys):
    """Re-fetching must not turn #69's bound into an unbounded hold. If the
    source no longer has the manifest's meetings (removed, or the meetingId
    changed), the loss is now proven by a fresh fetch and is recorded as before."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {
        "meetings": [dict(_meeting(), meetingId="SOMETHING-ELSE")]}})
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch,
        _sidecar_with_one_thread(_correct_hash()), refetch)
    assert len(refetch.calls) == 1
    assert result["abandoned_dates"] == ["2026-05-14"]
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::")]
    assert len(errors) == 1
    assert "re-fetched" in errors[0]          # the record says absence was re-checked


def test_a_refetch_that_returns_an_empty_day_is_still_lost(
        fake_client, tmp_path, monkeypatch):
    """A single-day NDL fetch writes the file even when the day has no meetings.
    An empty day is evidence of absence, not a failure to observe."""
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": []}})
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch,
        _sidecar_with_one_thread(_correct_hash()), refetch)
    assert result["abandoned_dates"] == ["2026-05-14"]


def test_a_refetch_that_fails_keeps_the_sidecar(fake_client, tmp_path, monkeypatch):
    """A fetch that did not complete observed nothing, so it cannot prove the
    raw is gone. Fail closed: keep (held) this run and try again tomorrow."""
    refetch = _FakeRefetch(answer="ndl fetch exited 1")
    sidecar = _sidecar_with_one_thread(_correct_hash())   # b1 still in_progress
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch, sidecar, refetch)
    assert len(refetch.calls) == 1
    assert result["abandoned_dates"] == []
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_a_refetcher_that_raises_keeps_the_sidecar_and_does_not_crash_collect(
        fake_client, tmp_path, monkeypatch):
    """A raise here would abort Collect under set -e and take every other date's
    publish down (#65) — over a fetch that was only meant to rescue one."""
    def boom(date_str, raw_dir, meeting_ids, deadline=None):
        raise OSError("network is down")
    sidecar = _sidecar_with_one_thread(_correct_hash())   # b1 still in_progress
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch, sidecar, boom)
    assert result["abandoned_dates"] == []
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


def test_the_refetch_is_only_for_a_sidecar_about_to_be_written_off(
        fake_client, tmp_path, monkeypatch):
    """Load stays bounded: no fetch when the sidecar is not over-age, when raw for
    its meetings is already on disk (nothing to rescue), or when it carries no
    date to fetch (dateless sidecars keep the #69 any-date check)."""
    # (a) raw already present -> kept without fetching.
    refetch = _FakeRefetch()
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = bs.HARD_FAIL_RETRIES
    _collect_over_age_with_refetch(
        fake_client, tmp_path / "a", monkeypatch, sidecar, refetch,
        raw_files={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    assert refetch.calls == []

    # (b) not over-age -> the gate is never consulted.
    refetch = _FakeRefetch()
    sub = tmp_path / "b"
    os.makedirs(str(sub / "raw"))
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["retry_count"] = bs.HARD_FAIL_RETRIES
    bs.save_sidecar(str(sub / "pending" / "2026-05-14.json"), sidecar)
    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=str(sub / "pending"), threads_dir=str(sub / "t"),
        raw_dir=str(sub / "raw"), budget_seconds=0, poll_seconds=0,
        ci_commit=False, refetch_raw=refetch)
    assert refetch.calls == []

    # (c) dateless -> no date to fetch; judged as before.
    refetch = _FakeRefetch()
    sidecar = _sidecar_with_one_thread(_correct_hash())
    del sidecar["date"]
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path / "c", monkeypatch, sidecar, refetch)
    assert refetch.calls == []
    assert result["abandoned_dates"] == ["2026-05-14"]


def test_refetch_commands_fetch_only_the_sources_the_manifest_needs():
    """One day, one command per source the manifest's meetings came from — not
    the whole lookback and not every council."""
    import sys as _sys
    cmds = summarize._refetch_commands(
        "2026-05-14", "/raw",
        {"121705261X00120260514", "kantei_2026-05-14",
         "council_digital_denen_2026-05-14", "council_kisei_2026-05-14"})
    scripts = {os.path.basename(c[1]): c for c in cmds}
    assert all(c[0] == _sys.executable for c in cmds)
    assert len(cmds) == 4
    for c in cmds:
        assert c[c.index("--date-from") + 1] == "2026-05-14"
        assert c[c.index("--date-until") + 1] == "2026-05-14"
        assert c[c.index("--output-dir") + 1] == "/raw"
        assert "--lookback-days" not in c
    assert "fetch_ndl.py" in scripts and "fetch_kantei.py" in scripts
    councils = sorted(c[c.index("--council") + 1] for c in cmds if "--council" in c)
    assert councils == ["digital_denen", "kisei"]

    only_ndl = summarize._refetch_commands("2026-05-14", "/raw", {"X1", "X2"})
    assert [os.path.basename(c[1]) for c in only_ndl] == ["fetch_ndl.py"]


def test_refetch_raw_for_date_reports_every_way_a_fetch_can_fail(monkeypatch):
    """None only when every command exited 0; otherwise a reason naming it."""
    import subprocess as _sp

    class _Done:
        def __init__(self, rc):
            self.returncode = rc

    seen = []
    monkeypatch.setattr(summarize.subprocess, "run",
                        lambda cmd, **kw: seen.append((cmd, kw)) or _Done(0))
    assert summarize._refetch_raw_for_date("2026-05-14", "/raw", {"X1"}) is None
    assert len(seen) == 1 and seen[0][1].get("timeout")   # never unbounded

    monkeypatch.setattr(summarize.subprocess, "run", lambda cmd, **kw: _Done(2))
    reason = summarize._refetch_raw_for_date("2026-05-14", "/raw", {"X1"})
    assert reason and "fetch_ndl.py" in reason and "2" in reason

    def _timeout(cmd, **kw):
        raise _sp.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(summarize.subprocess, "run", _timeout)
    assert "timed out" in summarize._refetch_raw_for_date("2026-05-14", "/raw", {"X1"})

    def _oserror(cmd, **kw):
        raise OSError("no such interpreter")
    monkeypatch.setattr(summarize.subprocess, "run", _oserror)
    assert summarize._refetch_raw_for_date("2026-05-14", "/raw", {"X1"})


def test_the_daily_collect_is_wired_to_the_real_refetcher(monkeypatch, tmp_path):
    """The injection point defaults to "no fetch" so the rest of this suite never
    touches the network — which means production gets the rescue ONLY because
    main() passes the real fetcher. Pin that, or #78 is dead code."""
    seen = {}

    def fake_collect(client, members, model, **kw):
        seen.update(kw)
        return {"hard_fail": False, "systemic_dates": [], "suspect_dates": [],
                "held_dates": [], "abandoned_dates": [], "diagnostics": []}
    monkeypatch.setattr(summarize, "collect_pending_batches", fake_collect)
    monkeypatch.setattr(summarize.anthropic, "Anthropic", lambda: object())
    monkeypatch.setattr(summarize, "load_members", lambda p: {})
    monkeypatch.setattr(summarize, "save_members", lambda m, p: None)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    import pytest as _pytest
    with _pytest.raises(SystemExit) as exc:
        summarize.main(["--collect-pending", "--members-path",
                        str(tmp_path / "m.json")])
    assert exc.value.code == 0
    assert seen.get("refetch_raw") is summarize._refetch_raw_for_date


def test_the_refetch_shares_collects_time_budget(fake_client, tmp_path, monkeypatch):
    """Codex review on #78: a per-command 300s ceiling stacks across sources and
    sidecars and can outrun Collect's own budget, starving the polls after it.
    The gate hands its deadline down; past it nothing runs and the answer is a
    keep (absence not established), never a delete."""
    refetch = _FakeRefetch()
    _collect_over_age_with_refetch(
        fake_client, tmp_path / "a", monkeypatch,
        _sidecar_with_one_thread(_correct_hash()), refetch)
    assert refetch.deadlines and refetch.deadlines[0] is not None

    ran = []
    monkeypatch.setattr(summarize.subprocess, "run",
                        lambda cmd, **kw: ran.append(cmd))
    import time as _time
    reason = summarize._refetch_raw_for_date(
        "2026-05-14", "/raw", {"X1"}, deadline=_time.time() - 1)
    assert reason and "budget" in reason
    assert ran == []


def test_refetch_timeout_is_capped_by_the_deadline_and_stops_at_first_failure(
        monkeypatch):
    import time as _time

    class _Done:
        def __init__(self, rc):
            self.returncode = rc
    seen = []
    monkeypatch.setattr(summarize.subprocess, "run",
                        lambda cmd, **kw: seen.append(kw["timeout"]) or _Done(1))
    reason = summarize._refetch_raw_for_date(
        "2026-05-14", "/raw", {"X1", "kantei_2026-05-14"},
        deadline=_time.time() + 50)
    assert len(seen) == 1                     # the second source never ran
    assert 0 < seen[0] <= 50                  # not the 300s ceiling
    assert reason and "exited 1" in reason


def test_a_rescued_sidecar_goes_back_to_rebuild_and_resubmit(
        fake_client, tmp_path, monkeypatch):
    """The issue's payoff: once the re-fetch brings the manifest's raw back, the
    over-age sidecar is not merely kept — it returns to the normal path and is
    resubmitted from its manifest (its old results have expired)."""
    b = fake_client.messages.batches
    b.statuses["b1"] = "expired"
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch,
        _sidecar_with_one_thread(_correct_hash()), refetch)
    assert len(refetch.calls) == 1
    assert result["abandoned_dates"] == []
    sc = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert sc is not None
    assert bs.current_batch_id(sc) == "msgbatch_resub_1"   # a new attempt was pushed



# --- Review round 1 on #78: a rescue must lead somewhere ---------------------

def test_a_sidecar_no_rebuild_can_move_is_not_refetched_and_still_expires(
        fake_client, tmp_path, monkeypatch):
    """#69's bound must survive #78. NDL keeps transcripts, so a re-fetch nearly
    always brings raw back; for a sidecar that cannot be resubmitted anyway
    (stale schema, spent retries, a blocked marker) that would keep it held
    forever. Such a sidecar is not re-fetched and is written off as before."""
    restoring = {"ndl-2026-05-14.json": {"meetings": [_meeting()]}}
    cases = {
        "retry_exhausted": lambda sc: sc.update(retry_count=bs.HARD_FAIL_RETRIES),
        "stale_schema": lambda sc: sc.update(schema_version=bs.SCHEMA_VERSION - 1),
        "blocked": lambda sc: sc.update(blocked={"reason": "hash_mismatch"}),
    }
    for label, mutate in cases.items():
        sidecar = _sidecar_with_one_thread(_correct_hash())
        mutate(sidecar)
        refetch = _FakeRefetch(payloads=restoring)
        result = _collect_over_age_with_refetch(
            fake_client, tmp_path / label, monkeypatch, sidecar, refetch)
        assert refetch.calls == [], label
        assert result["abandoned_dates"] == ["2026-05-14"], label


def _collect_young_with_refetch(fake_client, tmp_path, status, refetch,
                                results=None):
    """A recent sidecar (no abandon gate), batch b1 in ``status``, no raw."""
    import json as _json
    from tests.conftest import _ResultEntry  # type: ignore
    pending_dir = str(tmp_path / "pending")
    raw_dir = str(tmp_path / "raw")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(str(tmp_path / "t"), exist_ok=True)
    bs.save_sidecar(os.path.join(pending_dir, "2026-05-14.json"),
                    _sidecar_with_one_thread(_correct_hash()))
    b = fake_client.messages.batches
    b.statuses["b1"] = status
    if results is not None:
        b.results_by_id["b1"] = [_ResultEntry(cid, "succeeded", text=_json.dumps(body))
                                 for cid, body in results.items()]
    b.next_id = "msgbatch_resub_1"
    b.statuses["msgbatch_resub_1"] = "in_progress"
    return summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=pending_dir, threads_dir=str(tmp_path / "t"), raw_dir=raw_dir,
        budget_seconds=0, poll_seconds=0, ci_commit=False, refetch_raw=refetch)


_GOOD_RESULT = {"s_abc_00": {"speeches": [{"speechOrder": 1, "tension": "確認",
                "summaries": {"easy": "e", "teen": "t", "adult": "a"}}],
                "commitments": []}}


def test_a_finished_batch_whose_raw_is_off_disk_is_refetched_and_assembled(
        fake_client, tmp_path):
    """The day after a rescue: the resubmitted batch has ended, but its date is
    outside the lookback so the morning's fetch did not bring raw back. Without
    a re-fetch here it is held as raw_date_missing — paid for, never assembled."""
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_young_with_refetch(fake_client, tmp_path, "ended", refetch,
                                         results=_GOOD_RESULT)
    assert len(refetch.calls) == 1
    assert result["held_dates"] == []
    assert not os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))  # collected
    assert os.path.exists(str(tmp_path / "t" / "2026-05-14.json"))           # published


def test_a_terminally_failed_batch_whose_raw_is_off_disk_is_refetched_and_rebuilt(
        fake_client, tmp_path):
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    _collect_young_with_refetch(fake_client, tmp_path, "expired", refetch)
    assert len(refetch.calls) == 1
    sc = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert bs.current_batch_id(sc) == "msgbatch_resub_1"


def test_a_finished_batch_whose_refetch_finds_nothing_is_held_as_before(
        fake_client, tmp_path):
    for label, refetch in (("empty", _FakeRefetch(
            payloads={"ndl-2026-05-14.json": {"meetings": []}})),
            ("failed", _FakeRefetch(answer="fetch_ndl.py exited 1"))):
        result = _collect_young_with_refetch(fake_client, tmp_path / label,
                                             "ended", refetch, results=_GOOD_RESULT)
        assert len(refetch.calls) == 1, label
        assert result["held_dates"] == ["2026-05-14"], label
        assert result["diagnostics"][0]["reason"] == "raw_date_missing", label


def test_no_refetch_for_a_running_batch_or_when_raw_is_on_disk(fake_client, tmp_path):
    refetch = _FakeRefetch()
    _collect_young_with_refetch(fake_client, tmp_path / "running", "in_progress",
                                refetch)
    assert refetch.calls == []

    import json as _json
    sub = tmp_path / "present"
    os.makedirs(str(sub / "raw"))
    with open(str(sub / "raw" / "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    refetch = _FakeRefetch()
    _collect_young_with_refetch(fake_client, sub, "ended", refetch,
                                results=_GOOD_RESULT)
    assert refetch.calls == []



def test_a_partly_present_manifest_refetches_only_the_missing_source(
        fake_client, tmp_path):
    """Codex final review on #78: one source's raw on disk must not stop the
    re-fetch of another's. NDL meeting M1 is present, kantei is not."""
    import json as _json
    sub = tmp_path / "partial"
    os.makedirs(str(sub / "raw"))
    with open(str(sub / "raw" / "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"].append({"meeting_id": "kantei_2026-05-14",
                                "outcome": sidecar["meetings"][0]["outcome"],
                                "threads": []})
    bs.save_sidecar(str(sub / "pending" / "2026-05-14.json"), sidecar)
    fake_client.messages.batches.statuses["b1"] = "ended"
    refetch = _FakeRefetch()
    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=str(sub / "pending"), threads_dir=str(sub / "t"),
        raw_dir=str(sub / "raw"), budget_seconds=0, poll_seconds=0,
        ci_commit=False, refetch_raw=refetch)
    assert [c[2] for c in refetch.calls] == [{"kantei_2026-05-14"}]


# --- Final review on #78: keep only what a rebuild can actually use ----------

def test_a_refetch_that_brings_back_only_part_of_a_manifest_is_still_lost(
        fake_client, tmp_path, monkeypatch):
    """Some raw back is not a rebuild. If the re-fetched date still lacks one of
    the manifest's meetings (e.g. a press conference under an earlier cabinet,
    which kantei's scraper does not read), verify can only HOLD it — no retry
    spent — so keeping it would re-fetch and hold it every morning forever."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"].append({"meeting_id": "kantei_2026-05-14",
                                "outcome": sidecar["meetings"][0]["outcome"],
                                "threads": []})
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_over_age_with_refetch(fake_client, tmp_path, monkeypatch,
                                            sidecar, refetch)
    assert len(refetch.calls) == 1
    assert result["abandoned_dates"] == ["2026-05-14"]


def test_a_sidecar_one_retry_short_is_not_refetched(fake_client, tmp_path, monkeypatch):
    """Resubmitting records the current attempt first (+1), so at
    HARD_FAIL_RETRIES - 1 a rescue would only end in retry_exhausted with nothing
    submitted. Already-terminal attempts are not counted twice."""
    restoring = {"ndl-2026-05-14.json": {"meetings": [_meeting()]}}
    short = _sidecar_with_one_thread(_correct_hash())
    short["retry_count"] = bs.HARD_FAIL_RETRIES - 1
    refetch = _FakeRefetch(payloads=restoring)
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path / "short", monkeypatch, short, refetch)
    assert refetch.calls == []
    assert result["abandoned_dates"] == ["2026-05-14"]

    recorded = _sidecar_with_one_thread(_correct_hash())
    recorded["retry_count"] = bs.HARD_FAIL_RETRIES - 1
    recorded["attempts"][-1]["terminal_status"] = "expired"
    recorded["attempts"][-1]["terminal_at"] = "2026-06-06T00:00:00Z"
    refetch = _FakeRefetch(payloads=restoring)
    _collect_over_age_with_refetch(
        fake_client, tmp_path / "recorded", monkeypatch, recorded, refetch)
    assert len(refetch.calls) == 1


def test_a_failed_gate_refetch_is_not_repeated_after_the_poll(
        fake_client, tmp_path, monkeypatch):
    """A fetch that just failed would fail the same way seconds later, and each
    attempt can cost up to REFETCH_TIMEOUT_SECONDS of Collect's budget."""
    fake_client.messages.batches.statuses["b1"] = "ended"
    refetch = _FakeRefetch(answer="fetch_ndl.py exited 1")
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch,
        _sidecar_with_one_thread(_correct_hash()), refetch)
    assert len(refetch.calls) == 1
    assert result["abandoned_dates"] == []


def test_could_resubmit_never_raises_on_a_malformed_attempts_field():
    """Codex final review on #78. It runs before the schema check; today the age
    computation rejects these shapes first, but this must not depend on that."""
    for attempts in ({"0": {}}, 7, "x", [None], [[1]]):
        sc = _sidecar_with_one_thread(_correct_hash())
        sc["attempts"] = attempts
        summarize._could_resubmit(sc)     # must not raise


def test_could_resubmit_counts_an_attempt_terminal_exactly_as_record_terminal_does():
    """Codex review round 4 on #78. ``record_terminal`` treats any non-None
    ``terminal_status`` as already terminal (no +1). Reading it by truthiness
    instead counted an empty string as a pending attempt, so a sidecar one
    resubmit from the limit was judged spent and written off unfetched."""
    sc = _sidecar_with_one_thread(_correct_hash())
    sc["retry_count"] = bs.HARD_FAIL_RETRIES - 1
    sc["attempts"][-1]["terminal_status"] = ""
    assert summarize._could_resubmit(sc) is True


def test_a_refetched_sidecar_whose_manifest_cannot_be_verified_is_held_not_crashed(
        fake_client, tmp_path, monkeypatch):
    """Codex review round 4 on #78. If verifying the re-fetched raw raises (a
    hand-damaged manifest), the gate keeps the sidecar — but letting it fall
    through to the ended path ran the same verification again, outside any
    guard, and the raise aborted Collect and the morning's publish. Before #78
    this over-age sidecar never reached that path (no raw, so it was written
    off); the re-fetch is what brings it there, so the re-fetch must not."""
    sidecar = _sidecar_with_one_thread(_correct_hash())
    del sidecar["meetings"][0]["threads"]
    fake_client.messages.batches.statuses["b1"] = "ended"
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_over_age_with_refetch(fake_client, tmp_path, monkeypatch,
                                            sidecar, refetch)
    assert len(refetch.calls) == 1
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(str(tmp_path / "pending" / "2026-05-14.json"))


# --- Review round 5 on #78 ---------------------------------------------------

def test_a_transient_raw_read_failure_after_refetch_is_not_a_damaged_manifest(
        fake_client, tmp_path, monkeypatch):
    """Codex review round 5. Reading the re-fetched raw back can fail for a
    reason that is gone tomorrow (an OSError). Filing that as a damaged
    manifest wrote the blocked marker, so the next run skipped the re-fetch and
    deleted a sidecar that a fresh runner could have rebuilt. A read failure is
    a keep; only the manifest itself failing to verify is a block."""
    import sys as _sys
    real = summarize._load_meetings_for_date

    def flaky(date_str, raw_dir):
        if _sys._getframe(1).f_code.co_name == "_refetch_then_reason_not_to_abandon":
            raise OSError("transient")
        return real(date_str, raw_dir)
    monkeypatch.setattr(summarize, "_load_meetings_for_date", flaky)
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_over_age_with_refetch(
        fake_client, tmp_path, monkeypatch,
        _sidecar_with_one_thread(_correct_hash()), refetch)
    assert result["abandoned_dates"] == []
    kept = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
    assert not kept.get("blocked")


def test_a_damaged_manifest_with_its_raw_on_disk_is_held_not_crashed(
        fake_client, tmp_path):
    """Codex review round 5: the hold has to be where the unguarded check is,
    not only in the re-fetch path. A sidecar whose raw is already on disk (a
    young one, or an over-age one under a widened lookback) never goes through
    the re-fetch, and reached the same KeyError on the ended path."""
    import json as _json
    os.makedirs(str(tmp_path / "raw"))
    with open(str(tmp_path / "raw" / "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    for status in ("ended", "expired"):
        # A fresh sidecar per status, so the second pass cannot inherit
        # whatever the first one wrote (Claude review, final round).
        sidecar = _sidecar_with_one_thread(_correct_hash())
        del sidecar["meetings"][0]["threads"]
        bs.save_sidecar(str(tmp_path / "pending" / "2026-05-14.json"), sidecar)
        fake_client.messages.batches.statuses["b1"] = status
        result = summarize.collect_pending_batches(
            fake_client, members={}, model="claude-x",
            pending_dir=str(tmp_path / "pending"), threads_dir=str(tmp_path / "t"),
            raw_dir=str(tmp_path / "raw"), budget_seconds=0, poll_seconds=0,
            ci_commit=False, refetch_raw=_FakeRefetch())
        assert result["held_dates"] == ["2026-05-14"], status
        kept = bs.load_sidecar(str(tmp_path / "pending" / "2026-05-14.json"))
        assert kept["blocked"]["reason"] == "manifest_unverifiable", status


def test_a_partial_refetch_write_off_says_what_came_back(
        fake_client, tmp_path, monkeypatch, capsys):
    """Codex review round 5: when part of the manifest's raw came back, the
    record must not say its raw is not on disk — it is, partly — and must name
    what verification found, or an operator goes looking for the wrong thing."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    sidecar = _sidecar_with_one_thread(_correct_hash())
    sidecar["meetings"].append({"meeting_id": "kantei_2026-05-14",
                                "outcome": sidecar["meetings"][0]["outcome"],
                                "threads": []})
    refetch = _FakeRefetch(payloads={"ndl-2026-05-14.json": {"meetings": [_meeting()]}})
    result = _collect_over_age_with_refetch(fake_client, tmp_path, monkeypatch,
                                            sidecar, refetch)
    assert result["abandoned_dates"] == ["2026-05-14"]
    errors = [ln for ln in capsys.readouterr().out.splitlines()
              if ln.startswith("::error::") and "permanently lost" in ln]
    assert len(errors) == 1
    assert "raw is not on disk" not in errors[0]
    assert "raw_missing" in errors[0]


def test_could_resubmit_refuses_an_attempt_without_a_terminal_status_key():
    """Claude review round 5: record_terminal indexes the key, so a rescue of
    such a sidecar would end in a KeyError out of Collect on its resubmit."""
    sc = _sidecar_with_one_thread(_correct_hash())
    del sc["attempts"][-1]["terminal_status"]
    assert summarize._could_resubmit(sc) is False


def test_a_damaged_manifest_hold_names_the_error_and_not_a_rebuild(
        fake_client, tmp_path, monkeypatch, capsys):
    """Claude review round 5: the generic held line says rebuilding reproduces
    the failure, but nothing was rebuilt, and the exception never reached the
    annotation — the operator could not tell a damaged manifest from anything
    else, nor that the sidecar will be written off."""
    import json as _json
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    os.makedirs(str(tmp_path / "raw"))
    with open(str(tmp_path / "raw" / "ndl-2026-05-14.json"), "w", encoding="utf-8") as f:
        _json.dump({"meetings": [_meeting()]}, f, ensure_ascii=False)
    sidecar = _sidecar_with_one_thread(_correct_hash())
    del sidecar["meetings"][0]["threads"]
    bs.save_sidecar(str(tmp_path / "pending" / "2026-05-14.json"), sidecar)
    fake_client.messages.batches.statuses["b1"] = "ended"
    summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=str(tmp_path / "pending"), threads_dir=str(tmp_path / "t"),
        raw_dir=str(tmp_path / "raw"), budget_seconds=0, poll_seconds=0,
        ci_commit=False, refetch_raw=_FakeRefetch())
    held = [ln for ln in capsys.readouterr().out.splitlines()
            if "manifest_unverifiable" in ln]
    assert held
    text = " ".join(held)
    assert "KeyError" in text
    assert "reproduces this failure exactly" not in text
    assert "not by itself a reason to write this sidecar off" in text
    assert "before then" in text                  # the results' deadline is real



def test_a_sidecar_that_fails_verification_is_never_written_off(
        fake_client, tmp_path, monkeypatch):
    """Final review round on #78 (codex + Claude, same root as rounds 4-5). A
    raise inside verification can come from the raw's inner shape
    ("speeches": null) as well as from a damaged manifest, and a later fetch
    fixes the first. Blocking it stopped the re-fetch and wrote the sidecar off
    the next morning. Its marker must not stop the re-fetch: held across runs,
    with its raw gone in between — red, not a delete, while the check raises
    (CLAUDE.md's fail-closed exception)."""
    import json as _json
    import shutil as _shutil
    bad_raw = {"ndl-2026-05-14.json": {"meetings": [dict(_meeting(), speeches=None)]}}
    sidecar = _sidecar_with_one_thread(_correct_hash())
    fake_client.messages.batches.statuses["b1"] = "ended"
    result = _collect_over_age_with_refetch(fake_client, tmp_path, monkeypatch,
                                            sidecar, _FakeRefetch(payloads=bad_raw))
    assert result["abandoned_dates"] == []
    path = str(tmp_path / "pending" / "2026-05-14.json")
    assert bs.load_sidecar(path)["blocked"]["reason"] == "manifest_unverifiable"

    _shutil.rmtree(str(tmp_path / "raw"))          # next morning: fresh runner
    os.makedirs(str(tmp_path / "raw"))
    refetch = _FakeRefetch(payloads=bad_raw)
    result = summarize.collect_pending_batches(
        fake_client, members={}, model="claude-x",
        pending_dir=str(tmp_path / "pending"), threads_dir=str(tmp_path / "t"),
        raw_dir=str(tmp_path / "raw"), budget_seconds=0, poll_seconds=0,
        ci_commit=False, refetch_raw=refetch)
    assert len(refetch.calls) == 1                  # still re-fetched
    assert result["abandoned_dates"] == []
    assert result["held_dates"] == ["2026-05-14"]
    assert os.path.exists(path)
