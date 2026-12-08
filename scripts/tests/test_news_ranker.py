"""news_ranker against the REAL SDK request path, with no network (#80).

The ranker is an auxiliary layer. The other tests drive a fake client whose
``create(**params)`` checks the project's own allowlist (#58) but never the
SDK's real signature, so an SDK release that drops or renames a keyword
argument passes the whole suite green. That is not hypothetical: anthropic 1.x removed
``temperature`` from ``messages.create()``'s signature, and the ranker's
``temperature=0`` became a ``TypeError`` raised before any request was sent.
``rank_news_articles`` swallows every exception and falls back to Bing's top
results, so production would have kept running — green, and unranked.

So this test builds a real ``anthropic.Anthropic`` and swaps only the
transport (``httpx2.MockTransport``): the SDK's own argument handling, request
building and response parsing all run. It asserts both halves — the ranking
came from the model (not the fallback), and the request on the wire still
carries ``temperature: 0`` (the ranker's determinism, which the CLAUDE.md
"What IS allowed" paragraph relies on).
"""

import json

import anthropic
import httpx2

from pipeline.news_ranker import rank_news_articles


def _client(seen):
    def handler(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant",
            "model": "claude-haiku-4-5-20251001",
            "content": [{"type": "text",
                         "text": '{"selected_indices": [3, 1], "reasoning": "x"}'}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })
    return anthropic.Anthropic(
        api_key="test-not-a-key",
        base_url="http://mock.invalid",
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
        max_retries=0,
    )


def test_the_ranker_reaches_the_api_through_the_real_sdk_signature():
    seen = []
    candidates = [{"title": f"a{i}", "url": f"https://example.com/{i}"}
                  for i in range(5)]
    thread = {"id": "t_0000000001", "topic": "AI規制"}

    kept = rank_news_articles(_client(seen), thread, candidates, max_keep=2)

    assert len(seen) == 1, (
        "the ranker never reached the transport — the SDK refused the call "
        "client-side and rank_news_articles fell back to Bing's order")
    assert kept == [candidates[3], candidates[1]], (
        "the result is not the model's selection, so it is the fallback")
    assert seen[0].get("temperature") == 0, (
        "the request on the wire no longer carries temperature=0")
