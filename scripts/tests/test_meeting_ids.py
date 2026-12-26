"""Two meetings of one source on one date must not share a meetingId (#168).

kantei and the council adapters built the id from (source, date) alone, so a
date with two press conferences (2026-12-23: ``1223kaiken.html`` and
``1223kaiken2.html``) or three working-group meetings of one council
(2026-12-02, 規制改革推進会議) wrote the same ``meetingId`` twice. Everything
downstream keys on it — ``make_batch_custom_id`` hashes it, so the summary batch
carried duplicate ``custom_id``s and the Batches API refused the whole date with a
400, three mornings running. These tests pin the id at the adapter (where the
collision is made) and drive the raw an adapter writes through the real batch
path, against a fake that refuses duplicate ``custom_id``s the way the API does.
"""

import json

import pytest

import summarize
from sources.base import FetchResult, RawMeeting, RawSpeech, SourceAdapter
from sources.council import CouncilAdapter
from sources.kantei import KanteiAdapter

from .test_systemic_failure import _stub_grouping

DATE = "2026-05-14"


def _speech(order=1, source_url="http://x"):
    return RawSpeech(speaker="X", speaker_group="G", speaker_position="P",
                     text="実質的な質疑です", order=order, source_url=source_url)


def _raw_meeting(meeting_id, url, pdf_url=None, date=DATE):
    return RawMeeting(meeting_id=meeting_id, source="council-kisei", house="審議会",
                      meeting_name="規制改革推進会議", date=date, meeting_url=url,
                      pdf_url=pdf_url,
                      speeches=[_speech(source_url=pdf_url or url)])


class _Adapter(SourceAdapter):
    source_id = "council-kisei"
    source_label = "test"

    def fetch(self, date_from, date_until, **kwargs):  # pragma: no cover
        raise NotImplementedError


def _write(tmp_path, meetings):
    result = FetchResult(source="council-kisei", fetched_at="now", date_from=DATE,
                         date_until=DATE, total_speeches=len(meetings),
                         meetings=meetings)
    raw_dir = tmp_path / "raw"
    path = _Adapter().write_output(result, output_dir=str(raw_dir))
    with open(path, encoding="utf-8") as f:
        return str(raw_dir), json.load(f)["meetings"]


def _wg(name):
    base = "https://www8.cao.go.jp/kisei-kaikaku/kisei/meeting/wg"
    return _raw_meeting(f"council_kisei_{DATE}", f"{base}/{name}/agenda.html",
                        pdf_url=f"{base}/{name}/minutes.pdf")


# ---------------------------------------------------------------------------
# The fake must refuse what the API refuses, or the e2e test below proves nothing
# ---------------------------------------------------------------------------

def test_the_fake_batches_endpoint_refuses_duplicate_custom_ids(fake_client):
    req = {"custom_id": "s_abc_00", "params": {}}
    with pytest.raises(Exception, match="custom_id"):
        fake_client.messages.batches.create(requests=[req, dict(req)])


# ---------------------------------------------------------------------------
# Adapter level
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("filename, expected", [
    ("1223kaiken.html", "kantei_2026-12-23"),
    ("1223kaiken2.html", "kantei_2026-12-23-2"),
])
def test_kantei_id_comes_from_the_conference_url(monkeypatch, filename, expected):
    """From the URL, not from what else was listed that day: the canonical page
    keeps the id every published conference already has, and a second one gets
    the same id on every run whether or not the first is in the window."""
    adapter = KanteiAdapter()
    monkeypatch.setattr(adapter, "_get", lambda url: "")
    monkeypatch.setattr(adapter, "_parse_conference", lambda html, url="": [_speech()])
    url = f"https://www.kantei.go.jp/jp/105/statement/2026/{filename}"
    meeting = adapter._fetch_conference(url, "2026-12-23", "会見")
    assert meeting.meeting_id == expected


def _council_meeting(monkeypatch, pdf_url, date="2026-12-02"):
    adapter = CouncilAdapter("kisei")
    monkeypatch.setattr(adapter, "_get_bytes", lambda url: b"")
    monkeypatch.setattr(adapter, "_extract_pdf_text", lambda b: "text")
    monkeypatch.setattr(adapter, "_parse_attendees", lambda text: {})
    monkeypatch.setattr(adapter, "_build_fullname_map", lambda text: {})
    monkeypatch.setattr(adapter, "_parse_speeches_brackets",
                        lambda text, source_url=None: [_speech()])
    monkeypatch.setattr(adapter, "_parse_speeches",
                        lambda text, role_map, fullname_map=None, source_url=None:
                        [_speech()])
    return adapter._fetch_meeting({"date": date, "pdf_url": pdf_url,
                                   "page_url": pdf_url})


def test_a_council_id_comes_from_its_own_minutes_not_from_its_neighbours(
    monkeypatch,
):
    """Collision-only suffixes re-keyed a meeting whenever a second meeting of
    the same date came or went between runs — a published meeting summarized
    again, or a batch in flight whose manifest no longer matched raw. The id
    must be a function of the meeting alone."""
    base = "https://www8.cao.go.jp/kisei-kaikaku/kisei/meeting/wg"
    ai = _council_meeting(monkeypatch, f"{base}/2611_01ai/261202/ai01_minutes.pdf")
    medical = _council_meeting(
        monkeypatch, f"{base}/2611_02medical/261202/medical01_minutes.pdf")
    again = _council_meeting(monkeypatch, f"{base}/2611_01ai/261202/ai01_minutes.pdf")
    assert ai.meeting_id != medical.meeting_id
    assert ai.meeting_id == again.meeting_id
    assert ai.meeting_id.startswith("council_kisei_2026-12-02-")
    assert "_" not in ai.meeting_id[len("council_kisei_2026-12-02"):]


def test_colliding_ids_are_made_unique_when_written(tmp_path):
    _, meetings = _write(tmp_path, [_wg("2611_01ai"), _wg("2611_02medical"),
                                    _wg("2611_03ig")])
    ids = [m["meetingId"] for m in meetings]
    assert len(set(ids)) == 3
    for m in meetings:
        assert m["issueID"] == m["meetingId"]
        assert m["meetingId"].startswith(f"council_kisei_{DATE}-")
        assert all(s["speechID"].startswith(m["meetingId"] + "_")
                   for s in m["speeches"])


def test_the_suffix_depends_on_the_meeting_not_on_its_position(tmp_path):
    _, a = _write(tmp_path / "a", [_wg("2611_01ai"), _wg("2611_02medical")])
    _, b = _write(tmp_path / "b", [_wg("2611_02medical"), _wg("2611_01ai")])
    by_url = lambda ms: {m["pdfURL"]: m["meetingId"] for m in ms}  # noqa: E731
    assert by_url(a) == by_url(b)


def test_one_meeting_listed_twice_is_written_once(tmp_path):
    """Distinct ids for the copies would publish one conference twice."""
    _, meetings = _write(tmp_path, [_wg("2611_01ai"), _wg("2611_01ai"),
                                    _wg("2611_02medical")])
    assert len(meetings) == 2
    assert len({m["meetingId"] for m in meetings}) == 2


def test_a_meeting_alone_on_its_date_keeps_its_id(tmp_path):
    """Published threads are keyed by a hash of this id (auto-resume reads it
    back out of the thread id), so changing it re-summarizes the meeting."""
    _, meetings = _write(tmp_path, [_wg("2611_01ai")])
    assert [m["meetingId"] for m in meetings] == [f"council_kisei_{DATE}"]


def test_the_refetch_still_names_the_council_of_a_suffixed_id(tmp_path):
    """_refetch_commands recovers the council from the id by rsplit on "_"; a
    suffix containing "_" would make it fetch a council that does not exist."""
    _, meetings = _write(tmp_path, [_wg("2611_01ai"), _wg("2611_02medical")])
    cmds = summarize._refetch_commands(DATE, str(tmp_path),
                                       [m["meetingId"] for m in meetings])
    assert len(cmds) == 1
    assert cmds[0][cmds[0].index("--council") + 1] == "kisei"
    kantei = summarize._refetch_commands("2026-12-23", str(tmp_path),
                                         ["kantei_2026-12-23-2"])
    assert [c[1].endswith("fetch_kantei.py") for c in kantei] == [True]


# ---------------------------------------------------------------------------
# End to end: the raw an adapter writes, through the real batch submission
# ---------------------------------------------------------------------------

def test_a_date_with_two_meetings_of_one_source_reaches_the_batch_api(
    fake_client, tmp_path, monkeypatch,
):
    """The 2026-12-24..26 failure: the batch was refused with a 400 and the date
    exited 3 (EXIT_SYSTEMIC_FAILURE). Now it submits, and with a zero timeout
    the batch is left pending — exit 0."""
    _stub_grouping(monkeypatch)
    raw_dir, _ = _write(tmp_path, [_wg("2611_01ai"), _wg("2611_02medical")])
    monkeypatch.setattr(summarize.anthropic, "Anthropic", lambda *a, **k: fake_client)

    code = summarize.run_pipeline(
        date_str=DATE, raw_dir=raw_dir,
        output_dir=str(tmp_path / "threads"),
        members_path=str(tmp_path / "members.json"),
        batch=True, batch_timeout_seconds=0, batch_poll_seconds=0,
        pending_dir=str(tmp_path / "pending"),
    )

    assert code == 0
    [requests] = fake_client.messages.batches.created_requests
    ids = [r["custom_id"] for r in requests]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_a_meeting_published_under_its_old_id_is_not_summarized_again(
    fake_client, tmp_path, monkeypatch,
):
    """The ids #168 changed: a meeting published under the date-only id is
    still recognised by its speeches' sourceUrl, so it is not summarized a
    second time; the meeting that was never published still is."""
    _stub_grouping(monkeypatch)
    published, new = _wg("2611_01ai"), _wg("2611_02medical")
    raw_dir, raw = _write(tmp_path, [published, new])
    old_hash = summarize.hashlib.sha256(
        f"council_kisei_{DATE}".encode("utf-8")).hexdigest()[:6]
    threads_dir = tmp_path / "threads"
    threads_dir.mkdir()
    (threads_dir / f"{DATE}.json").write_text(json.dumps([{
        "id": f"t_{DATE.replace('-', '')}_{old_hash}_01", "date": DATE,
        "source": "council",
        "speeches": [{"sourceUrl": raw[0]["speeches"][0]["speechURL"]}],
    }]), encoding="utf-8")
    monkeypatch.setattr(summarize.anthropic, "Anthropic", lambda *a, **k: fake_client)

    code = summarize.run_pipeline(
        date_str=DATE, raw_dir=raw_dir, output_dir=str(threads_dir),
        members_path=str(tmp_path / "members.json"),
        batch=True, batch_timeout_seconds=0, batch_poll_seconds=0,
        pending_dir=str(tmp_path / "pending"),
    )

    assert code == 0
    [requests] = fake_client.messages.batches.created_requests
    asked = {r["custom_id"] for r in requests}
    assert asked == {summarize.make_batch_custom_id(raw[1]["meetingId"], 0)}


def _run_batch(fake_client, tmp_path, monkeypatch, raw_dir, threads_dir, date):
    monkeypatch.setattr(summarize.anthropic, "Anthropic", lambda *a, **k: fake_client)
    code = summarize.run_pipeline(
        date_str=date, raw_dir=raw_dir, output_dir=str(threads_dir),
        members_path=str(tmp_path / "members.json"),
        batch=True, batch_timeout_seconds=0, batch_poll_seconds=0,
        pending_dir=str(tmp_path / "pending"),
    )
    [requests] = fake_client.messages.batches.created_requests
    return code, {r["custom_id"] for r in requests}


def _published(threads_dir, date, meeting_id, source_url):
    h = summarize.hashlib.sha256(meeting_id.encode("utf-8")).hexdigest()[:6]
    threads_dir.mkdir(exist_ok=True)
    (threads_dir / f"{date}.json").write_text(json.dumps([{
        "id": f"t_{date.replace('-', '')}_{h}_01", "date": date, "source": "x",
        "speeches": [{"sourceUrl": source_url}],
    }]), encoding="utf-8")


def test_a_hash_that_belongs_to_another_page_does_not_mark_a_conference_published(
    fake_client, tmp_path, monkeypatch,
):
    """Before #168 a lone 1223kaiken2.html was published as kantei_<date>. The
    canonical 1223kaiken.html now owns that id, so a hash match alone would
    skip it forever; the URL says the published threads are the other page's."""
    date = "2026-03-11"
    page = "https://www.kantei.go.jp/jp/105/statement/2026/0311kaiken{}.html"
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    meetings = []
    for marker in ("", "2"):
        url = page.format(marker)
        mid = KanteiAdapter._meeting_id(date, url)
        meetings.append({"meetingId": mid, "house": "内閣", "meeting": "会見",
                         "date": date, "source": "kantei", "speeches": [{
                             "speechOrder": 1, "speech": "実質的な質疑です",
                             "speaker": "X", "speakerGroup": "G",
                             "speakerPosition": "P", "speechURL": url}]})
    (raw_dir / f"kantei-{date}.json").write_text(
        json.dumps({"meetings": meetings}, ensure_ascii=False), encoding="utf-8")
    threads_dir = tmp_path / "threads"
    _published(threads_dir, date, f"kantei_{date}", page.format("2"))
    _stub_grouping(monkeypatch)

    code, asked = _run_batch(fake_client, tmp_path, monkeypatch, str(raw_dir),
                             threads_dir, date)

    assert code == 0
    assert asked == {summarize.make_batch_custom_id(f"kantei_{date}", 0)}


def test_a_progress_file_does_not_hide_what_the_threads_file_holds(
    fake_client, tmp_path, monkeypatch,
):
    """An interrupted run's progress listing some other meeting used to skip the
    threads-file check entirely, re-summarizing a meeting published under its
    pre-#168 id."""
    _stub_grouping(monkeypatch)
    raw_dir, raw = _write(tmp_path, [_wg("2611_01ai"), _wg("2611_02medical")])
    threads_dir = tmp_path / "threads"
    _published(threads_dir, DATE, f"council_kisei_{DATE}",
               raw[0]["speeches"][0]["speechURL"])
    (threads_dir / f"{DATE}.progress.json").write_text(
        json.dumps({"completed": ["some_other_meeting"], "failed": []}),
        encoding="utf-8")

    code, asked = _run_batch(fake_client, tmp_path, monkeypatch, raw_dir,
                             threads_dir, DATE)

    assert code == 0
    assert asked == {summarize.make_batch_custom_id(raw[1]["meetingId"], 0)}
