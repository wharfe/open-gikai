"""Tests for the cross-thread linker (#26).

The linker is an auxiliary layer (CLAUDE.md "What IS allowed"): it decides which
threads surface next to each other, never what a speech says. These tests pin
the same-meeting relaxation added for #26 and the guards that keep it from
re-introducing the procedural false links d5dbd1a removed.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pipeline.linker import link_threads  # noqa: E402


def _thread(tid, keywords, committee="国民生活・経済に関する調査会",
            date="2026-03-04", topic=None, house="参議院"):
    return {
        "id": tid,
        "date": date,
        "house": house,
        "committee": committee,
        "topic": topic or f"topic {tid}",
        "speeches": [{"keywords": list(keywords)}],
    }


def _related_ids(thread):
    return sorted(l["threadId"] for l in thread.get("relatedThreads", []))


def test_same_meeting_threads_sharing_one_topical_keyword_are_linked():
    # Shape of the 国民生活・経済に関する調査会 case in #26: a common theme,
    # but only one shared keyword because the AI keywords are thread-specific.
    a = _thread("a", ["人口減少", "L字カーブ", "20代女性流出"])
    b = _thread("b", ["人口減少", "アドバンス・ケア・プランニング"])
    link_threads([a, b])
    assert _related_ids(a) == ["b"]
    assert _related_ids(b) == ["a"]
    assert a["relatedThreads"][0]["relationship"] == "関連議論"


def test_one_shared_keyword_across_committees_is_not_enough():
    a = _thread("a", ["人口減少", "L字カーブ"], committee="総務委員会")
    b = _thread("b", ["人口減少", "介護人材"], committee="厚生労働委員会")
    link_threads([a, b])
    assert "relatedThreads" not in a
    assert "relatedThreads" not in b


def test_one_shared_keyword_same_committee_other_date_is_not_enough():
    a = _thread("a", ["人口減少", "L字カーブ"], date="2026-03-04")
    b = _thread("b", ["人口減少", "介護人材"], date="2026-03-11")
    link_threads([a, b])
    assert "relatedThreads" not in a
    assert "relatedThreads" not in b


def test_procedural_keyword_alone_does_not_link_same_meeting():
    a = _thread("a", ["感謝", "L字カーブ"])
    b = _thread("b", ["感謝", "介護人材"])
    link_threads([a, b])
    assert "relatedThreads" not in a


def test_generic_process_keyword_alone_does_not_link_same_meeting():
    # Words observed in the corpus that describe how the session ran, not
    # what it was about (e.g. 時間切れ / 発言者指名 in this very committee).
    for generic in ["スケジュール", "質問終了", "時間切れ", "発言者指名", "検討"]:
        a = _thread("a", [generic, "L字カーブ"])
        b = _thread("b", [generic, "介護人材"])
        link_threads([a, b])
        assert "relatedThreads" not in a, generic
        assert "relatedThreads" not in b, generic


def test_two_shared_keywords_still_link_across_committees():
    # The pre-#26 rule is unchanged.
    a = _thread("a", ["人口減少", "地域格差", "x"], committee="総務委員会")
    b = _thread("b", ["人口減少", "地域格差", "y"], committee="厚生労働委員会",
                date="2026-05-01")
    link_threads([a, b])
    assert _related_ids(a) == ["b"]


def test_missing_committee_is_not_treated_as_the_same_meeting():
    a = _thread("a", ["人口減少", "L字カーブ"], committee="")
    b = _thread("b", ["人口減少", "介護人材"], committee="")
    link_threads([a, b])
    assert "relatedThreads" not in a


def test_same_committee_name_in_the_other_house_is_not_the_same_meeting():
    # 衆議院 and 参議院 both have e.g. 予算委員会, and both can sit on one day.
    a = _thread("a", ["人口減少", "L字カーブ"], committee="予算委員会")
    b = _thread("b", ["人口減少", "介護人材"], committee="予算委員会")
    a["house"], b["house"] = "衆議院", "参議院"
    link_threads([a, b])
    assert "relatedThreads" not in a


def test_missing_house_is_not_treated_as_the_same_meeting():
    for house in ["", None]:
        a = _thread("a", ["人口減少", "L字カーブ"], house=house)
        b = _thread("b", ["人口減少", "介護人材"], house=house)
        link_threads([a, b])
        assert "relatedThreads" not in a, repr(house)
