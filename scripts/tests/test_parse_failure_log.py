"""What the log keeps about a model response that is not readable JSON (#169).

The message used to carry only the first 200 characters. Both observed failures
broke later than that, so the log could not tell a response cut off at the
ceiling from one that ended normally with broken JSON inside. These tests drive
each call site with a broken body and read the log record an operator would see.
"""

import logging

import pytest

from pipeline.grouper import extract_meeting_outcome, group_meeting
from pipeline.grouper import _parse_json_response as parse_grouping
from pipeline.summarizer import (
    _parse_json_response as parse_summary,
    fetch_summary_results,
    parse_summary_text,
    summarize_thread,
)
from tests.conftest import _ResultEntry
from tests.test_determinism import MEETING, _voted_meeting

# Fenced like the real failures: a valid-looking start, an unescaped quote past
# the first 200 characters, and an ending that only the tail can show.
BROKEN = (
    '```json\n{"speeches": [\n  {"text": "' + "あ" * 300
    + 'いわゆる"例外"の扱い"}\n], "note": "END-OF-BODY"}\n```'
)
# The same body cut mid-string, as max_tokens leaves it.
CUT = BROKEN[:330] + "CUT-HERE"


def _assert_diagnosable(line: str, body: str, stop_reason: str, tail_mark: str):
    # All on the record's first line: the head that follows contains newlines,
    # and a grep for ERROR returns only the first.
    first = line.splitlines()[0]
    assert f"length={len(body)}" in first
    assert f"stop_reason={stop_reason}" in first
    assert tail_mark in first
    # The head is still there; the new fields are in addition to it.
    assert body[:200] in line


def _error(caplog, needle: str) -> str:
    lines = [r.getMessage() for r in caplog.records
             if r.levelno == logging.ERROR and needle in r.getMessage()]
    assert len(lines) == 1, lines
    return lines[0]


@pytest.mark.parametrize("body,stop_reason,mark", [
    (BROKEN, "end_turn", "END-OF-BODY"),
    (CUT, "max_tokens", "CUT-HERE"),
], ids=["ended", "truncated"])
def test_sync_calls_report_the_unreadable_response(fake_client, body, stop_reason, mark):
    """group_meeting and summarize_thread raise; their callers log the exception."""
    fake_client.messages.create_text = body
    fake_client.messages.create_stop_reason = stop_reason

    with pytest.raises(ValueError) as grouping:
        group_meeting(fake_client, MEETING, model="claude-x")
    _assert_diagnosable(str(grouping.value), body, stop_reason, mark)

    with pytest.raises(ValueError) as summary:
        summarize_thread(fake_client, MEETING, {"topic": "T"},
                         MEETING["speeches"], model="claude-x")
    _assert_diagnosable(str(summary.value), body, stop_reason, mark)


def test_sync_outcome_logs_the_unreadable_response(fake_client, caplog):
    fake_client.messages.create_text = CUT
    fake_client.messages.create_stop_reason = "max_tokens"

    with caplog.at_level(logging.ERROR):
        extract_meeting_outcome(fake_client, _voted_meeting(), model="claude-x")

    _assert_diagnosable(_error(caplog, "Failed to extract outcome"),
                        CUT, "max_tokens", "CUT-HERE")


@pytest.mark.parametrize("body,stop_reason,mark,needle", [
    (BROKEN, "end_turn", "END-OF-BODY", "Failed to parse batch result s_x_00"),
    # Truncation has its own message, which must carry the same fields.
    (CUT, "max_tokens", "CUT-HERE", "Batch result s_x_00 truncated at max_tokens"),
], ids=["ended", "truncated"])
def test_batch_logs_the_unreadable_response(
        fake_client, caplog, body, stop_reason, mark, needle):
    entry = _ResultEntry("s_x_00", "succeeded", text=body, stop_reason=stop_reason)
    entry.result.message.usage = type("Usage", (), {"output_tokens": 16384})()
    fake_client.messages.batches.results_by_id["b1"] = [entry]

    with caplog.at_level(logging.ERROR):
        results = fetch_summary_results(fake_client, "b1")

    assert results == {"s_x_00": None}      # still unusable, still not raised
    _assert_diagnosable(_error(caplog, needle), body, stop_reason, mark)


@pytest.mark.parametrize("parse", [parse_grouping, parse_summary, parse_summary_text])
def test_a_caller_without_a_stop_reason_says_so(parse):
    """batch.py, bulk_batch.py and the repair path pass the text alone. "None"
    would read as an answer from the API."""
    with pytest.raises(ValueError) as e:
        parse(BROKEN)
    _assert_diagnosable(str(e.value), BROKEN, "(not passed by caller)", "END-OF-BODY")


def test_trailing_whitespace_is_counted_and_visible():
    """A run of blank output is itself a cause, and parsing strips it first."""
    body = '{"threads": [' + "\n" * 500
    with pytest.raises(ValueError) as e:
        parse_grouping(body)
    first = str(e.value).splitlines()[0]
    assert f"length={len(body)}" in first
    assert "tail='" + "\\n" * 200 + "'" in first
