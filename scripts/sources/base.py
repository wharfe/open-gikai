"""Abstract base class for source adapters.

All source adapters produce a common intermediate format that the downstream
AI pipeline (summarize.py / batch.py) can consume without modification.
"""

from __future__ import annotations

import os
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Optional

# `pipeline` is a sibling package of `sources`; add scripts/ so it resolves
# however this adapter was imported (fetch_*.py at the top level, or a test).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline.jsonio import write_json_atomic  # noqa: E402


@dataclass
class RawSpeech:
    """A single speech/statement in a meeting or event."""

    speaker: str
    speaker_group: Optional[str] = None  # party / affiliation
    speaker_position: Optional[str] = None  # title / role
    speaker_yomi: Optional[str] = None  # reading (hiragana)
    text: str = ""
    order: int = 0
    source_url: Optional[str] = None


@dataclass
class RawMeeting:
    """A meeting or event containing speeches.

    This is the common unit that the AI pipeline processes.
    Regardless of the original source, every adapter must produce
    a list of RawMeeting instances.
    """

    meeting_id: str
    source: str  # "ndl", "kantei", "council", etc.
    house: str  # "衆議院", "参議院", "内閣", "審議会", etc.
    meeting_name: str  # committee name, "首相記者会見", etc.
    date: str  # "YYYY-MM-DD"
    session: Optional[int] = None
    meeting_url: Optional[str] = None
    pdf_url: Optional[str] = None
    speeches: list[RawSpeech] = field(default_factory=list)


@dataclass
class FetchResult:
    """Result of a source fetch operation."""

    source: str
    fetched_at: str
    date_from: str
    date_until: str
    total_speeches: int
    meetings: list[RawMeeting]


class SourceAdapter(ABC):
    """Base class for all source adapters."""

    @property
    @abstractmethod
    def source_id(self) -> str:
        """Short identifier for this source (e.g. 'ndl', 'kantei')."""
        ...

    @property
    @abstractmethod
    def source_label(self) -> str:
        """Human-readable label (e.g. '国会会議録', '首相記者会見')."""
        ...

    @abstractmethod
    def fetch(
        self,
        date_from: str,
        date_until: str,
        **kwargs,
    ) -> FetchResult:
        """Fetch records for the given date range.

        Returns a FetchResult containing RawMeeting instances in the
        common intermediate format.
        """
        ...

    def write_output(self, result: FetchResult, output_dir: str = "data/raw") -> str:
        """Write fetch result to a JSON file. Returns the file path."""
        os.makedirs(output_dir, exist_ok=True)

        prefix = self.source_id
        if result.date_from == result.date_until:
            filename = f"{prefix}-{result.date_from}.json"
        else:
            filename = f"{prefix}-{result.date_from}_{result.date_until}.json"

        payload = {
            "metadata": {
                "source": self.source_id,
                "sourceLabel": self.source_label,
                "fetchedAt": result.fetched_at,
                "dateFrom": result.date_from,
                "dateUntil": result.date_until,
                "totalSpeeches": result.total_speeches,
                "totalMeetings": len(result.meetings),
            },
            "meetings": [
                _meeting_to_dict(m, mid)
                for m, mid in zip(result.meetings,
                                  _unique_meeting_ids(result.meetings))
            ],
        }

        filepath = os.path.join(output_dir, filename)
        write_json_atomic(filepath, payload)

        return filepath

    def write_output_by_meeting_date(
        self,
        result: FetchResult,
        output_dir: str = "data/raw",
    ) -> list[tuple[str, str, int]]:
        """Split a multi-date FetchResult by meeting date and write per-date files.

        Returns a list of (meeting_date, filepath, speech_count) tuples for
        each date that had at least one meeting. Each output file uses the
        single-date filename convention (e.g. ``ndl-2026-04-10.json``) so the
        downstream summarizer can pick it up without changes.
        """
        from collections import defaultdict

        by_date: dict[str, list] = defaultdict(list)
        for meeting in result.meetings:
            if meeting.date:
                by_date[meeting.date].append(meeting)

        written: list[tuple[str, str, int]] = []
        for meeting_date, meetings in sorted(by_date.items()):
            single = FetchResult(
                source=result.source,
                fetched_at=result.fetched_at,
                date_from=meeting_date,
                date_until=meeting_date,
                total_speeches=sum(len(m.speeches) for m in meetings),
                meetings=meetings,
            )
            filepath = self.write_output(single, output_dir=output_dir)
            written.append((meeting_date, filepath, single.total_speeches))

        return written


def _unique_meeting_ids(meetings: list[RawMeeting]) -> list[str]:
    """Each meeting's id, made unique within one output file (#168).

    The council adapters build the id from (council, date) alone, so three
    working groups of one council meeting on one day shared it — and every
    downstream key is that id: the summary batch's ``custom_id`` (refused by
    the API as a duplicate, failing the whole date), the thread-id hash that
    auto-resume reads back, and the resume path's meetings-by-id map.

    Only ids that actually collide change, so a meeting alone on its date keeps
    the id its published threads were made under (changing it would make
    auto-resume summarize it again). A colliding meeting gets ``-`` plus a hash
    of its own URL, so the id does not depend on listing order. What it cannot
    avoid: a meeting published alone under the bare id is re-summarized under
    a suffixed one if a second meeting of the same date appears on a later
    run. No "_" in the suffix: ``_refetch_commands`` recovers the council by
    splitting the id on its last "_".
    """
    from collections import Counter
    import hashlib

    counts = Counter(m.meeting_id for m in meetings)
    ids = []
    for m in meetings:
        mid = m.meeting_id
        if counts[mid] > 1:
            key = m.pdf_url or m.meeting_url or ""
            mid = f"{mid}-{hashlib.sha256(key.encode('utf-8')).hexdigest()[:8]}"
        ids.append(mid)
    # Same URL twice (or no URL at all): fall back to position, which is the
    # best that is left — a duplicate id is a refused batch.
    taken = Counter(ids)
    seen: Counter = Counter()
    for i, mid in enumerate(ids):
        if taken[mid] > 1:
            seen[mid] += 1
            ids[i] = f"{mid}-{seen[mid]}"
    return ids


def _meeting_to_dict(m: RawMeeting, meeting_id: Optional[str] = None) -> dict:
    """Convert RawMeeting to the dict format expected by the pipeline.

    Maps from the common dataclass format to the existing pipeline's
    expected field names for backward compatibility.
    """
    meeting_id = meeting_id or m.meeting_id
    return {
        "meetingId": meeting_id,
        "source": m.source,
        "issueID": meeting_id,  # pipeline uses issueID as key
        "house": m.house,
        "meeting": m.meeting_name,
        "issue": "",
        "date": m.date,
        "session": m.session or 0,
        "meetingURL": m.meeting_url or "",
        "pdfURL": m.pdf_url or "",
        "speeches": [
            {
                "speechID": f"{meeting_id}_{s.order}",
                "speechOrder": s.order,
                "speaker": s.speaker,
                "speakerYomi": s.speaker_yomi or "",
                "speakerGroup": s.speaker_group or "",
                "speakerPosition": s.speaker_position or "",
                "speakerRole": "",
                "speech": s.text,
                "speechURL": s.source_url or "",
            }
            for s in m.speeches
        ],
    }
