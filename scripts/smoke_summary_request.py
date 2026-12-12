#!/usr/bin/env python3
"""Ask the real API whether it still accepts the summary layer's request params (#54).

The local guards (test_determinism.py and conftest's fake client) know the param
set we send and the names rejected so far. They cannot know that the API started
refusing a param it accepted yesterday, which is what #51 was: every request of
the morning came back 400. This sends one request per builder, with a small
fictional input, and prints the API's own message when one is refused.

It decides nothing about the publish. daily-batch.yml records the exit code,
publishes as usual, and turns the run red afterwards.

Exit codes (the workflow reads them; test_smoke_summary_request.py pins both):
    0  all three requests were accepted
    5  the API answered at least one with a 400. Usually a refused param, but a
       spend limit set in the Console is a 400 too, so read the message
    6  no refusal, but a 408/409/429/5xx or a network failure left at least one
       request unanswered: a warning, the next morning asks again
    1  something else kept a request from being checked (credentials, model id,
       our own code): the check itself needs a person

Not covered: a refusal only the Batches endpoint makes, and a refusal of a
``max_tokens`` value the builders do not use.
"""

from __future__ import annotations

import inspect
import sys
from typing import Optional, Tuple

import anthropic
import httpx2

from pipeline.grouper import build_grouping_request, build_outcome_request
from pipeline.summarizer import build_summary_request
from summarize import DEFAULT_MODEL

EXIT_ACCEPTED = 0
EXIT_NOT_CHECKED = 1
EXIT_REJECTED = 5
EXIT_TRANSIENT = 6

# Per read, not per request; the workflow bounds the whole process. The SDK
# default (600s, two retries) could hold the publish for over an hour.
TIMEOUT = httpx2.Timeout(60, connect=5.0)

# Fictional, and the same every morning. The chair's speech has to mention a
# 附帯決議 and be over 50 characters, or build_outcome_request has nothing to ask.
MEETING = {
    "meetingId": "smoke",
    "house": "衆議院",
    "meeting": "動作確認委員会",
    "date": "2026-01-01",
    "speeches": [
        {"speechOrder": 1, "speaker": "確認用発言者", "speakerGroup": "",
         "speakerPosition": "",
         "speech": "図書館の開館時間を一時間延ばすことを提案します。"},
        {"speechOrder": 2, "speaker": "確認用委員長", "speakerGroup": "",
         "speakerPosition": "委員長",
         "speech": "本案に対する附帯決議案を議題といたします。図書館の開館時間の延長に"
                   "当たり、職員の勤務時間に配慮することを求めるものです。採決の結果、"
                   "本附帯決議案は可決されました。"},
    ],
}
THREAD = {"topic": "図書館の開館時間"}


KINDS = ("grouping", "outcome", "summary")


def build_params(kind: str, model: str) -> Optional[dict]:
    """The params the daily builder returns, or None if it had nothing to ask."""
    if kind == "grouping":
        request = build_grouping_request(MEETING, "smoke-grouping", model)
    elif kind == "outcome":
        request = build_outcome_request(MEETING, "smoke-outcome", model)
    else:
        request = build_summary_request(
            MEETING, THREAD, MEETING["speeches"], "smoke-summary", model)
    return request and request["params"]


def call_kwargs(create, params: dict) -> dict:
    """``params`` as keyword arguments that reach the request body unchanged.

    A batch request carries the builder's dict as it is, but the SDK's create()
    raises a TypeError, before sending anything, for a param it does not declare
    (``temperature``, since anthropic 1.x). Those go through ``extra_body``, so
    the API is the one that answers.
    """
    declared = inspect.signature(create).parameters
    if any(p.kind is p.VAR_KEYWORD for p in declared.values()):
        return dict(params)
    kwargs = {k: v for k, v in params.items() if k in declared}
    undeclared = {k: v for k, v in params.items() if k not in declared}
    if undeclared:
        kwargs["extra_body"] = undeclared
    return kwargs


def check(client, kind: str, model: str) -> Tuple[int, str]:
    """Build and send one request. Returns (its exit code, what happened)."""
    create = client.messages.create
    try:
        params = build_params(kind, model)
        if params is None:
            return EXIT_NOT_CHECKED, "the builder returned no request for the fixed input"
        response = create(**call_kwargs(create, params), timeout=TIMEOUT)
    except anthropic.BadRequestError as e:
        return EXIT_REJECTED, e.message
    except anthropic.APIConnectionError as e:  # includes APITimeoutError
        # The SDK wraps anything raised while sending, our own mistakes too.
        # A malformed key or base URL fails the same way every morning, so only
        # what the network did counts as transient.
        cause = e.__cause__
        network = (isinstance(cause, httpx2.TransportError)
                   and not isinstance(cause, (httpx2.LocalProtocolError,
                                              httpx2.UnsupportedProtocol)))
        return (EXIT_TRANSIENT if network else EXIT_NOT_CHECKED), \
            f"{type(e).__name__}: {e} ({type(cause).__name__})"
    except anthropic.APIStatusError as e:
        transient = e.status_code in (408, 409, 429) or e.status_code >= 500
        return (EXIT_TRANSIENT if transient else EXIT_NOT_CHECKED), e.message
    except Exception as e:  # noqa: BLE001 — one failure must not hide the others
        return EXIT_NOT_CHECKED, f"{type(e).__name__}: {e}"
    # A proxy's HTML page with a 200 comes back from the SDK as a plain str.
    if getattr(response, "stop_reason", None) is None:
        return EXIT_NOT_CHECKED, "the 200 response is not a Messages API answer"
    return EXIT_ACCEPTED, "accepted"


def report(kind: str, code: int, detail: str) -> None:
    """One line per request, flushed: the workflow may kill this process later."""
    # A workflow command ends at the newline, so escape what would cut it short.
    detail = detail.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    prefix = {
        EXIT_ACCEPTED: "",
        EXIT_REJECTED: "::error::The API answered 400 to the ",
        EXIT_TRANSIENT: "::warning::Could not check the ",
        EXIT_NOT_CHECKED: "::error::Could not check the ",
    }[code]
    print(f"{prefix}{kind} request: {detail}", flush=True)


def run(client, model: str = DEFAULT_MODEL) -> int:
    codes = set()
    for kind in KINDS:
        code, detail = check(client, kind, model)
        report(kind, code, detail)
        codes.add(code)
    for code in (EXIT_REJECTED, EXIT_NOT_CHECKED, EXIT_TRANSIENT):
        if code in codes:
            return code
    return EXIT_ACCEPTED


if __name__ == "__main__":
    sys.exit(run(anthropic.Anthropic(max_retries=0)))
