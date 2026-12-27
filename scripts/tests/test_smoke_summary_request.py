"""The daily smoke test of the summary layer's request params (#54).

Two clients, because neither is enough alone. conftest's fake answers a sampling
param with the 400 of #51, but its ``create(**params)`` accepts any keyword; the
real SDK refuses ``temperature`` with a TypeError before sending anything, so
only a real client over ``httpx2.MockTransport`` (no network) shows whether the
param reaches the API at all.
"""

import json
import os
import pathlib
import subprocess

import anthropic
import httpx2
import pytest

import smoke_summary_request as smoke
from pipeline import grouper, summarizer
from summarize import DEFAULT_MODEL

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
KINDS = ["grouping", "outcome", "summary"]
BUILDERS = {
    "grouping": "build_grouping_request",
    "outcome": "build_outcome_request",
    "summary": "build_summary_request",
}


def _inject(monkeypatch, kind, **extra):
    """Make one builder return an extra param, as #47 did to all of them."""
    real = getattr(smoke, BUILDERS[kind])

    def patched(*args, **kwargs):
        request = real(*args, **kwargs)
        return {**request, "params": {**request["params"], **extra}}

    monkeypatch.setattr(smoke, BUILDERS[kind], patched)


def _status_error(status, message="boom"):
    body = {"type": "error", "error": {"type": "x", "message": message}}
    response = httpx2.Response(
        status, json=body,
        request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    client = anthropic.Anthropic(api_key="test-not-a-key")
    return client._make_status_error(f"Error code: {status} - {body}",
                                     body=body, response=response)


def _answer(fake_client, monkeypatch, *outcomes):
    """Script the fake's answers: an exception is raised, None is a success."""
    real = fake_client.messages.create
    queue = list(outcomes)

    def create(**params):
        outcome = queue.pop(0)
        if outcome is not None:
            raise outcome
        return real(**params)

    monkeypatch.setattr(fake_client.messages, "create", create)
    return queue


def _sdk_client(seen, status=200, payload=None):
    def handler(request):
        seen.append(json.loads(request.content))
        if isinstance(payload, str):
            return httpx2.Response(status, text=payload)
        return httpx2.Response(status, json=payload or {
            "id": "msg_test", "type": "message", "role": "assistant",
            "model": DEFAULT_MODEL, "content": [{"type": "text", "text": "{}"}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })
    return anthropic.Anthropic(
        api_key="test-not-a-key", base_url="http://mock.invalid", max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))


# ---------- what is sent ----------

def test_smoke_sends_exactly_what_the_three_builders_return(fake_client, monkeypatch):
    built = []
    for kind, name in BUILDERS.items():
        real = getattr(smoke, name)

        def spy(*args, _real=real, **kwargs):
            request = _real(*args, **kwargs)
            built.append(request["params"])
            return request

        monkeypatch.setattr(smoke, name, spy)

    assert smoke.run(fake_client) == smoke.EXIT_ACCEPTED

    sent = [dict(call) for call in fake_client.messages.create_calls]
    timeouts = [call.pop("timeout") for call in sent]
    assert len(built) == 3
    assert sent == built
    assert {call["model"] for call in sent} == {DEFAULT_MODEL}
    for timeout in timeouts:
        assert (timeout.read, timeout.connect) == (60, 5.0)


def test_smoke_builders_match_what_the_daily_sync_calls_send(fake_client):
    """The daily run sends grouping and outcome from hand-written keyword
    arguments, not from the builders the smoke test uses. max_tokens is the one
    documented difference; anything else would let the smoke test pass on params
    the morning does not send."""
    built = {kind: smoke.build_params(kind, DEFAULT_MODEL) for kind in KINDS}
    fake_client.messages.create_text = '{"threads": []}'
    grouper.group_meeting(fake_client, smoke.MEETING, DEFAULT_MODEL)
    fake_client.messages.create_text = (
        '{"result": null, "resolution": null, "status": "ongoing"}')
    grouper.extract_meeting_outcome(fake_client, smoke.MEETING, DEFAULT_MODEL)
    fake_client.messages.create_text = '{"speeches": []}'
    summarizer.summarize_thread(fake_client, smoke.MEETING, smoke.THREAD,
                                smoke.MEETING["speeches"], DEFAULT_MODEL)

    def comparable(params):
        return {k: v for k, v in params.items() if k not in ("max_tokens", "timeout")}

    assert [comparable(c) for c in fake_client.messages.create_calls] == [
        comparable(built[kind]) for kind in KINDS]


# ---------- a rejected param ----------

@pytest.mark.parametrize("kind", KINDS)
def test_smoke_reports_the_api_message_when_a_builder_param_is_rejected(
        fake_client, monkeypatch, capsys, kind):
    _inject(monkeypatch, kind, temperature=0)

    assert smoke.run(fake_client) == smoke.EXIT_REJECTED

    errors = [l for l in capsys.readouterr().out.splitlines()
              if l.startswith("::error::")]
    assert len(errors) == 1
    assert kind in errors[0]
    assert "`temperature` is deprecated for this model." in errors[0]
    assert len(fake_client.messages.create_calls) == 2, (
        "the other two kinds must still be checked")


def test_smoke_rejection_survives_the_real_sdk_signature(monkeypatch, capsys):
    message = "`temperature` is deprecated for this model."
    seen = []
    client = _sdk_client(seen, 400, {"type": "error", "error": {
        "type": "invalid_request_error", "message": message}})
    _inject(monkeypatch, "summary", temperature=0)

    assert smoke.run(client) == smoke.EXIT_REJECTED
    assert len(seen) == 3
    assert seen[2]["temperature"] == 0, "the param never reached the request body"
    assert message in capsys.readouterr().out


def test_smoke_passes_on_the_real_sdk_with_the_current_params():
    seen = []
    assert smoke.run(_sdk_client(seen)) == smoke.EXIT_ACCEPTED
    assert [set(body) for body in seen] == [
        {"max_tokens", "messages", "model", "output_config", "system", "thinking"}] * 3


def test_smoke_counts_a_spend_limit_400_as_a_rejection(
        fake_client, monkeypatch, capsys):
    """Same status and error type as a rejected param, and just as fatal to the
    morning's summaries; the message is what tells the reader which it is."""
    text = "You have reached your specified API usage limits."
    _answer(fake_client, monkeypatch, _status_error(400, text), None, None)
    assert smoke.run(fake_client) == smoke.EXIT_REJECTED
    assert text in capsys.readouterr().out


# ---------- everything that is not an answer ----------

@pytest.mark.parametrize("status", [408, 409, 429, 500, 503, 529])
def test_smoke_treats_a_transient_status_as_a_warning(
        fake_client, monkeypatch, capsys, status):
    _answer(fake_client, monkeypatch, None, _status_error(status), None)
    assert smoke.run(fake_client) == smoke.EXIT_TRANSIENT
    out = capsys.readouterr().out
    assert "::warning::" in out and "::error::" not in out


@pytest.mark.parametrize("raised, expected", [
    (httpx2.ConnectError("refused"), "EXIT_TRANSIENT"),
    (httpx2.ReadError("reset"), "EXIT_TRANSIENT"),
    (httpx2.RemoteProtocolError("disconnected"), "EXIT_TRANSIENT"),
    (httpx2.ReadTimeout("slow"), "EXIT_TRANSIENT"),
    (httpx2.ConnectTimeout("slow"), "EXIT_TRANSIENT"),
    (httpx2.LocalProtocolError("Illegal header value"), "EXIT_NOT_CHECKED"),
    (httpx2.UnsupportedProtocol("no scheme"), "EXIT_NOT_CHECKED"),
    (RuntimeError("bug"), "EXIT_NOT_CHECKED"),
], ids=lambda v: type(v).__name__ if isinstance(v, Exception) else v)
def test_smoke_tells_a_network_failure_from_a_request_that_never_left(
        raised, expected):
    """The SDK wraps whatever the transport raises in an APIConnectionError, so
    a key with a newline in it looks like an outage, and would stay a green
    warning every morning. Raised in the transport to keep that wrapping."""
    def handler(request):
        raise raised

    client = anthropic.Anthropic(
        api_key="test-not-a-key", base_url="http://mock.invalid", max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)))
    assert smoke.run(client) == getattr(smoke, expected)


@pytest.mark.parametrize("error", [
    _status_error(401), _status_error(402), _status_error(403),
    _status_error(404), TypeError("no credentials"),
], ids=["401", "402", "403", "404", "TypeError"])
def test_smoke_says_so_when_nothing_was_checked(
        fake_client, monkeypatch, capsys, error):
    _answer(fake_client, monkeypatch, error, None, None)
    assert smoke.run(fake_client) == smoke.EXIT_NOT_CHECKED
    assert "::error::" in capsys.readouterr().out


def test_smoke_is_not_checked_when_a_builder_has_nothing_to_ask(
        fake_client, monkeypatch):
    monkeypatch.setattr(smoke, "build_outcome_request", lambda *a, **k: None)
    assert smoke.run(fake_client) == smoke.EXIT_NOT_CHECKED
    assert len(fake_client.messages.create_calls) == 2


@pytest.mark.parametrize("kind", KINDS)
def test_smoke_still_checks_the_others_when_one_builder_raises(
        fake_client, monkeypatch, capsys, kind):
    def broken(*args, **kwargs):
        raise KeyError("placeholder")

    monkeypatch.setattr(smoke, BUILDERS[kind], broken)
    assert smoke.run(fake_client) == smoke.EXIT_NOT_CHECKED
    assert len(fake_client.messages.create_calls) == 2
    assert f"::error::Could not check the {kind} request: KeyError" \
        in capsys.readouterr().out


def test_smoke_does_not_accept_a_200_that_is_not_a_message():
    assert smoke.run(_sdk_client([], payload="<html></html>")) \
        == smoke.EXIT_NOT_CHECKED


@pytest.mark.parametrize("outcomes, expected", [
    ((_status_error(429), _status_error(400), _status_error(401)), "EXIT_REJECTED"),
    ((_status_error(429), _status_error(401), None), "EXIT_NOT_CHECKED"),
])
def test_smoke_reports_the_most_serious_outcome(
        fake_client, monkeypatch, outcomes, expected):
    left = _answer(fake_client, monkeypatch, *outcomes)
    assert smoke.run(fake_client) == getattr(smoke, expected)
    assert left == [], "a failure must not stop the remaining checks"


def test_smoke_annotation_stays_on_one_line(fake_client, monkeypatch, capsys):
    """A workflow command ends at the newline; the rest would be plain log."""
    _answer(fake_client, monkeypatch, _status_error(400, "100%\nsecond"), None, None)
    smoke.run(fake_client)
    line = next(l for l in capsys.readouterr().out.splitlines()
                if l.startswith("::error::"))
    assert "second" in line and "100%25" in line


def test_smoke_annotates_each_request_before_sending_the_next(
        fake_client, monkeypatch):
    """`timeout` may kill the process mid-run; a block-buffered stdout would
    take an already detected rejection with it."""
    flushed = []
    monkeypatch.setattr("builtins.print",
                        lambda *a, **k: flushed.append(k.get("flush")))
    smoke.run(fake_client)
    assert flushed == [True] * 3


# ---------- the workflow wiring ----------

def _steps():
    yaml = pytest.importorskip("yaml")
    path = REPO_ROOT / ".github" / "workflows" / "daily-batch.yml"
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    return spec["jobs"]["fetch-and-summarize"]["steps"]


def _smoke_and_verdict():
    steps = _steps()
    at = next(i for i, s in enumerate(steps) if s.get("id") == "smoke")
    verdict = next(i for i, s in enumerate(steps)
                   if "steps.smoke.outputs.rc" in str(s.get("env", {})))
    return steps, at, verdict


def _bash(run, tmp_path, **env):
    """Run a step's own shell the way Actions does (``bash -e``)."""
    out, summary = tmp_path / "output", tmp_path / "summary"
    out.touch(), summary.touch()
    proc = subprocess.run(
        ["bash", "-e", "-c", run], capture_output=True, text=True, cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(out),
             "GITHUB_STEP_SUMMARY": str(summary), **env})
    return proc, out.read_text(), summary.read_text()


def test_smoke_runs_before_collect_and_reds_the_run_after_the_publish():
    steps, at, verdict = _smoke_and_verdict()
    assert steps[at + 1].get("id") == "collect"
    assert "ANTHROPIC_API_KEY" in steps[at]["env"]
    commit = next(i for i, s in enumerate(steps) if s.get("id") == "commit")
    assert commit < verdict == len(steps) - 2
    for step in (steps[at], steps[verdict]):
        assert "if" not in step
        assert not step.get("continue-on-error")


@pytest.mark.parametrize("rc", [0, 1, 5, 6, 124])
def test_smoke_step_never_stops_the_publish(tmp_path, rc):
    steps, at, _ = _smoke_and_verdict()
    for name in ("python", "timeout"):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\nexit {rc}\n")
        stub.chmod(0o755)
    proc, output, _ = _bash(steps[at]["run"], tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert output == f"rc={rc}\n"


@pytest.mark.parametrize("rc, red", [
    ("0", False), ("6", False), ("5", True), ("1", True), ("2", True),
    ("124", True), ("137", True), ("", True),
])
def test_smoke_verdict_reds_the_run_unless_accepted_or_transient(tmp_path, rc, red):
    steps, _, verdict = _smoke_and_verdict()
    proc, _, summary = _bash(steps[verdict]["run"], tmp_path, SMOKE_RC=rc)
    assert (proc.returncode != 0) is red
    assert ("::error::" in proc.stdout) is red
    assert bool(summary) is red
    assert ("rejected" in summary) is (rc == "5")
    # This red skips the last step, the only place that says what several
    # suspect dates in one run mean.
    assert ("Two or more dates" in summary) is red


def test_smoke_workflow_codes_match_the_script():
    assert (smoke.EXIT_ACCEPTED, smoke.EXIT_NOT_CHECKED,
            smoke.EXIT_REJECTED, smoke.EXIT_TRANSIENT) == (0, 1, 5, 6)
