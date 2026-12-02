"""Cross-thread linking: detect related threads by shared legislation, keywords, or committee."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

log = logging.getLogger("pipeline.linker")

# Minimum keyword overlap ratio to consider threads related
KEYWORD_OVERLAP_THRESHOLD = 0.25
# Minimum shared keywords count
MIN_SHARED_KEYWORDS = 2

# Procedural keywords that appear in most threads and carry no topical signal
_PROCEDURAL_KEYWORDS = frozenset({
    "議事進行", "質疑開始", "質疑終了", "質問者交代", "感謝",
    "開会", "閉会", "散会", "休憩", "再開", "了承", "異議なし",
    "出席", "定足数", "議事録", "委員長", "座長", "挨拶",
})

# Threads cut from the same meeting (same house, committee and date) are linked on a
# single shared keyword (#26). The AI keywords are thread-specific enough that
# threads on one theme often share only one, so the 2-keyword rule left most
# of a meeting's threads unlinked. The 2-keyword rule still governs every
# other pair.
MIN_SHARED_KEYWORDS_SAME_MEETING = 1

# Keywords that describe how a session ran rather than what it was about.
# Harmless as one of two shared keywords, but too weak to link on their own,
# so they are ignored only by the single-keyword same-meeting rule. Collected
# from the single shared keywords this rule would otherwise link on in
# data/threads/ (2026-12-02).
_GENERIC_KEYWORDS = frozenset({
    "質問終了", "質疑応答", "質疑日程", "質問変更", "追加質問", "終了",
    "時間切れ", "時間制限", "発言者指名", "閉会中審査", "委員長一任", "議長",
    "座長整理", "理事会申合せ", "議席指定", "記名投票", "投票結果",
    "全会一致可決", "組替え動議", "緊急上程", "国会審議", "特別委員会設置",
    "小委員会設置", "検討", "慎重検討", "再考", "確認", "調査", "実態把握",
    "実態調査", "説明責任", "情報共有", "情報発信", "情報提供", "実効性",
    "横展開", "見える化", "透明化", "事務局", "制度設計", "スケジュール",
    "基本方針", "ガイドライン", "ガイドライン策定", "関係省庁連携",
    "関係機関連携", "早期実現", "不断の見直し", "中間取りまとめ",
})


def _extract_keywords(thread: dict) -> Set[str]:
    """Collect substantive keywords from a thread's speeches."""
    kws = set()
    for s in thread.get("speeches", []):
        kws.update(s.get("keywords", []))
    return kws - _PROCEDURAL_KEYWORDS


def _extract_legislation_names(thread: dict) -> Set[str]:
    """Extract bill/law names from topic and keywords using patterns."""
    names = set()
    topic = thread.get("topic", "")
    keywords = _extract_keywords(thread)

    # Patterns for legislation names
    patterns = [
        r"[\w・]+法案",
        r"[\w・]+法(?:改正|等)?",
        r"[\w・]+条約",
        r"[\w・]+協定",
        r"[\w・]+基本計画",
    ]

    for text in [topic] + list(keywords):
        for pat in patterns:
            for match in re.finditer(pat, text):
                name = match.group()
                # Filter out too-short or generic matches
                if len(name) >= 4:
                    names.add(name)

    return names


def _keyword_overlap(kw_a: Set[str], kw_b: Set[str]) -> Tuple[int, float]:
    """Compute keyword overlap count and ratio."""
    if not kw_a or not kw_b:
        return 0, 0.0
    shared = kw_a & kw_b
    ratio = len(shared) / min(len(kw_a), len(kw_b))
    return len(shared), ratio


def _determine_relationship(
    thread_a: dict,
    thread_b: dict,
    shared_laws: Set[str],
    shared_keywords: int,
    shared_topical_keywords: int = 0,
) -> Optional[str]:
    """Determine the relationship type between two threads.

    ``shared_topical_keywords`` is the shared count with _GENERIC_KEYWORDS
    removed; it only feeds the same-meeting rule.
    """
    same_committee = thread_a.get("committee") == thread_b.get("committee")
    same_date = thread_a.get("date") == thread_b.get("date")

    if shared_laws:
        if same_committee and not same_date:
            return "続き"
        return "同一法案"

    if shared_keywords >= MIN_SHARED_KEYWORDS:
        return "関連議論"

    # A missing house, committee or date is not evidence of the same meeting, and
    # 衆議院 and 参議院 share committee names (予算委員会) and can sit the same day.
    same_house = thread_a.get("house") == thread_b.get("house")
    if (same_committee and same_date and same_house
            and thread_a.get("committee") and thread_a.get("date")
            and thread_a.get("house")
            and shared_topical_keywords >= MIN_SHARED_KEYWORDS_SAME_MEETING):
        return "関連議論"

    return None


def link_threads(threads: List[dict]) -> List[dict]:
    """Add relatedThreads field to each thread based on content similarity.

    Modifies threads in-place and returns them.
    """
    if len(threads) < 2:
        return threads

    # Pre-compute per-thread data
    thread_data = []
    for t in threads:
        thread_data.append({
            "id": t.get("id", ""),
            "keywords": _extract_keywords(t),
            "laws": _extract_legislation_names(t),
            "committee": t.get("committee", ""),
            "date": t.get("date", ""),
            "topic": t.get("topic", ""),
        })

    # Compare all pairs
    links = defaultdict(list)  # thread_id -> [link_dicts]

    for i in range(len(threads)):
        for j in range(i + 1, len(threads)):
            a = thread_data[i]
            b = thread_data[j]

            # Skip self
            if a["id"] == b["id"]:
                continue

            # Check legislation overlap
            shared_laws = a["laws"] & b["laws"]

            # Check keyword overlap
            shared_count, overlap_ratio = _keyword_overlap(a["keywords"], b["keywords"])
            shared_topical = (
                len((a["keywords"] & b["keywords"]) - _GENERIC_KEYWORDS)
                if shared_count else 0
            )

            # Determine relationship
            rel = _determine_relationship(
                threads[i], threads[j], shared_laws, shared_count,
                shared_topical,
            )

            if not rel:
                # Check ratio-based threshold as fallback
                if overlap_ratio >= KEYWORD_OVERLAP_THRESHOLD and shared_count >= MIN_SHARED_KEYWORDS:
                    rel = "関連議論"

            if rel:
                links[a["id"]].append({
                    "threadId": b["id"],
                    "relationship": rel,
                    "topic": b["topic"],
                    "committee": b["committee"],
                    "date": b["date"],
                })
                links[b["id"]].append({
                    "threadId": a["id"],
                    "relationship": rel,
                    "topic": a["topic"],
                    "committee": a["committee"],
                    "date": a["date"],
                })

    # Apply links to threads
    linked_count = 0
    for t in threads:
        tid = t.get("id", "")
        if tid in links:
            t["relatedThreads"] = links[tid]
            linked_count += 1

    log.info("Linked %d/%d threads with related content", linked_count, len(threads))
    return threads
