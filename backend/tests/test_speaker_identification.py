"""Tests for the speaker-identification quality improvements.

- :func:`app.services.diarize._smooth_diarization` — post-processes
  pyannote turns so fragmented same-speaker turns are merged and short
  flickers are absorbed into the surrounding speaker.
- :func:`app.services.diarize.assign_speaker` — falls back to the
  temporally nearest turn instead of a hardcoded ``SPEAKER_00`` when a
  transcript segment overlaps no diarized turn.
- :func:`app.services.diarize.split_segments_by_speaker` — splits
  whisper segments at speaker boundaries using word timestamps, so a
  segment spanning two speakers becomes Teams-like rows.
- :func:`app.services.live_meetings.auto_map_speakers_to_participants` —
  only maps detected speakers to a REAL participant roster; meetings
  without a roster keep their ``SPEAKER_00``-style labels (no guessed
  display names).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import select

from app.db import get_session_factory
from app.models import Meeting, MeetingSource, MeetingStatus, TranscriptSegment
from app.services.diarize import (
    DiarizationSegment,
    _smooth_diarization,
    assign_speaker,
    split_segments_by_speaker,
)
from app.services.embeddings import chunk_transcript
from app.services.live_meetings import auto_map_speakers_to_participants
from app.services.transcribe import TranscriptSegmentResult, TranscriptWord


def _turn(start: float, end: float, label: str) -> DiarizationSegment:
    return DiarizationSegment(start=start, end=end, speaker_label=label)


# ---------------------------------------------------------------------------
# _smooth_diarization
# ---------------------------------------------------------------------------


def test_smooth_merges_same_speaker_turns_over_small_gap():
    """A 0.2s VAD gap between same-speaker turns is joined into one turn."""
    turns = [
        _turn(0.0, 5.0, "SPEAKER_00"),
        _turn(5.2, 9.0, "SPEAKER_00"),
        _turn(9.0, 14.0, "SPEAKER_01"),
    ]
    out = _smooth_diarization(turns)
    assert len(out) == 2
    assert out[0].start == 0.0
    assert out[0].end == 9.0
    assert out[0].speaker_label == "SPEAKER_00"


def test_smooth_does_not_merge_real_turn_taking():
    """Different speakers next to each other are never merged."""
    turns = [
        _turn(0.0, 5.0, "SPEAKER_00"),
        _turn(5.0, 9.0, "SPEAKER_01"),
        _turn(9.0, 14.0, "SPEAKER_02"),
    ]
    out = _smooth_diarization(turns)
    assert len(out) == 3


def test_smooth_absorbs_flicker_into_earlier_neighbor():
    """A 0.3s blip of SPEAKER_01 inside SPEAKER_00's turn is absorbed."""
    turns = [
        _turn(0.0, 10.0, "SPEAKER_00"),
        _turn(10.0, 10.3, "SPEAKER_01"),
        _turn(10.3, 20.0, "SPEAKER_00"),
    ]
    out = _smooth_diarization(turns)
    assert len(out) == 1
    assert out[0].speaker_label == "SPEAKER_00"
    assert out[0].end == 20.0


def test_smooth_absorbs_flicker_into_later_neighbor():
    """A blip closer to the following turn is absorbed backward into it."""
    turns = [
        _turn(0.0, 10.0, "SPEAKER_00"),
        _turn(10.0, 10.2, "SPEAKER_01"),
        _turn(10.5, 20.0, "SPEAKER_00"),
    ]
    out = _smooth_diarization(turns)
    assert len(out) == 1
    assert out[0].speaker_label == "SPEAKER_00"
    assert out[0].start == 0.0
    assert out[0].end == 20.0


def test_smooth_keeps_short_genuine_turn():
    """A short turn flanked by two DIFFERENT speakers is real turn-taking."""
    turns = [
        _turn(0.0, 5.0, "SPEAKER_00"),
        _turn(5.0, 5.3, "SPEAKER_01"),
        _turn(5.3, 10.0, "SPEAKER_02"),
    ]
    out = _smooth_diarization(turns)
    assert len(out) == 3


# ---------------------------------------------------------------------------
# speaker-count bounds passed to pyannote (_diarization_speaker_kwargs)
# ---------------------------------------------------------------------------


def test_diarization_speaker_kwargs_defaults():
    """Defaults bound clustering to 2-8 speakers so similar voices are
    not merged (the '6 speakers present, 5 detected' failure)."""
    from types import SimpleNamespace

    from app.services import diarize as d

    s = SimpleNamespace(diarization_min_speakers=2, diarization_max_speakers=8)
    assert d._diarization_speaker_kwargs(s) == {
        "min_speakers": 2,
        "max_speakers": 8,
    }


def test_diarization_speaker_kwargs_zero_disables_bound():
    """0 disables a bound (restores pure auto-detection on that side)."""
    from types import SimpleNamespace

    from app.services import diarize as d

    s = SimpleNamespace(diarization_min_speakers=0, diarization_max_speakers=0)
    assert d._diarization_speaker_kwargs(s) == {}
    s = SimpleNamespace(diarization_min_speakers=6, diarization_max_speakers=0)
    assert d._diarization_speaker_kwargs(s) == {"min_speakers": 6}


# ---------------------------------------------------------------------------
# assign_speaker
# ---------------------------------------------------------------------------


def test_assign_speaker_uses_max_overlap():
    diar = [_turn(0.0, 5.0, "SPEAKER_00"), _turn(5.0, 10.0, "SPEAKER_01")]
    assert assign_speaker(5.2, 8.0, diar) == "SPEAKER_01"


def test_assign_speaker_falls_back_to_nearest_turn():
    """A segment inside a gap must get the nearest speaker — not the
    hardcoded SPEAKER_00 default that mislabeled every such segment."""
    diar = [_turn(0.0, 5.0, "SPEAKER_00"), _turn(30.0, 40.0, "SPEAKER_01")]
    assert assign_speaker(8.0, 9.0, diar) == "SPEAKER_00"
    assert assign_speaker(20.0, 21.0, diar) == "SPEAKER_01"


def test_assign_speaker_empty_diarization_defaults_to_speaker_00():
    assert assign_speaker(0.0, 1.0, []) == "SPEAKER_00"


# ---------------------------------------------------------------------------
# split_segments_by_speaker (word-level speaker assignment)
# ---------------------------------------------------------------------------


def _word(start: float, end: float, text: str, prob: float = 0.9) -> TranscriptWord:
    return TranscriptWord(start=start, end=end, text=text, probability=prob)


def test_split_segments_by_speaker_splits_at_speaker_boundary():
    """A whisper segment spanning two speakers becomes two rows, each with
    the speaker detected by the diarization for its time span."""
    diar = [
        _turn(0.0, 3.0, "SPEAKER_00"),
        _turn(3.0, 6.0, "SPEAKER_01"),
    ]
    # Whisper word tokens carry a leading space for continuation words
    # ("hello", " world", ...), so joining reconstructs the text.
    seg = TranscriptSegmentResult(
        start=0.0,
        end=6.0,
        text="hello world good bye",
        confidence=0.9,
        words=[
            _word(0.0, 0.8, "hello"),
            _word(0.8, 1.6, " world"),
            _word(3.0, 3.6, "good"),
            _word(3.6, 4.2, " bye"),
        ],
    )
    out = split_segments_by_speaker([seg], diar)
    assert [s.speaker_label for s in out] == ["SPEAKER_00", "SPEAKER_01"]
    assert out[0].text == "hello world"
    assert out[1].text == "good bye"
    assert out[0].start == 0.0
    assert out[0].end == 1.6
    assert out[1].start == 3.0
    assert out[1].end == 4.2


def test_split_segments_by_speaker_falls_back_without_words():
    """Segments without word data are assigned whole via assign_speaker."""
    diar = [_turn(0.0, 5.0, "SPEAKER_00"), _turn(5.0, 10.0, "SPEAKER_01")]
    seg = TranscriptSegmentResult(
        start=5.2, end=8.0, text="middle", confidence=0.9, words=None
    )
    out = split_segments_by_speaker([seg], diar)
    assert len(out) == 1
    assert out[0].speaker_label == "SPEAKER_01"
    assert out[0].text == "middle"


def test_split_segments_by_speaker_merges_same_speaker_rows():
    """Consecutive rows of the same speaker separated by a tiny gap are
    joined into one row (Teams-style continuity)."""
    diar = [_turn(0.0, 5.0, "SPEAKER_00")]
    seg = TranscriptSegmentResult(
        start=0.0,
        end=4.6,
        text="one two three four",
        confidence=0.9,
        words=[
            _word(0.0, 1.0, "one"),
            _word(1.0, 2.0, " two"),
            _word(4.4, 4.6, " four"),
        ],
    )
    out = split_segments_by_speaker([seg], diar)
    assert len(out) == 1
    assert out[0].text == "one two four"
    assert out[0].start == 0.0
    assert out[0].end == 4.6


def test_split_segments_by_speaker_same_speaker_whole_segment():
    """A segment entirely inside one speaker's turn keeps that speaker and
    the original text."""
    diar = [_turn(0.0, 10.0, "SPEAKER_00")]
    seg = TranscriptSegmentResult(
        start=0.0,
        end=3.0,
        text="hello world",
        confidence=0.9,
        words=[_word(0.0, 1.2, "hello"), _word(1.2, 3.0, " world")],
    )
    out = split_segments_by_speaker([seg], diar)
    assert len(out) == 1
    assert out[0].speaker_label == "SPEAKER_00"
    assert out[0].text == "hello world"


def test_split_segments_by_speaker_absorbs_flicker_groups():
    """A short alternating blip inside one speaker's utterance is absorbed
    (mirrors the segment-level flicker policy), so one utterance does not
    become several choppy rows."""
    diar = [
        _turn(0.0, 5.0, "SPEAKER_00"),
        _turn(5.0, 5.3, "SPEAKER_01"),
        _turn(5.3, 10.0, "SPEAKER_00"),
    ]
    seg = TranscriptSegmentResult(
        start=0.0,
        end=10.0,
        text="yes sure no problem",
        confidence=0.9,
        words=[
            _word(0.0, 1.0, "yes"),
            _word(1.0, 2.0, " sure"),
            _word(5.0, 5.2, " no"),
            _word(5.2, 6.0, " problem"),
        ],
    )
    out = split_segments_by_speaker([seg], diar)
    # The 0.2s SPEAKER_01 blip is absorbed; the whole utterance stays
    # as one SPEAKER_00 row.
    assert len(out) == 1
    assert out[0].speaker_label == "SPEAKER_00"
    assert out[0].text == "yes sure no problem"


def test_split_segments_by_speaker_clamps_zero_duration_group():
    """A single word with start == end (faster-whisper artifact) never
    produces a zero-duration row."""
    diar = [_turn(0.0, 5.0, "SPEAKER_00")]
    seg = TranscriptSegmentResult(
        start=0.0,
        end=5.0,
        text="okay",
        confidence=0.9,
        words=[_word(1.0, 1.0, "okay")],
    )
    out = split_segments_by_speaker([seg], diar)
    assert len(out) == 1
    assert out[0].end > out[0].start


def test_smooth_word_speakers_keeps_real_alternation():
    """Real back-and-forth (two-word turns per speaker) is never
    collapsed by the word-level smoothing."""
    from app.services.diarize import _smooth_word_speakers

    labels = ["S00", "S00", "S01", "S01", "S00", "S00", "S01", "S01"]
    words = [_word(0.0, 1.0, "a") for _ in labels]
    assert _smooth_word_speakers(words, labels) == labels


def test_smooth_word_speakers_absorbs_single_word_flip():
    """A single-word flicker between two runs of the same other speaker is
    absorbed (the 3-word majority vote), so no one-word rows appear."""
    from app.services.diarize import _smooth_word_speakers

    labels = ["S00", "S00", "S01", "S00", "S00"]
    words = [_word(0.0, 1.0, "a") for _ in labels]
    assert _smooth_word_speakers(words, labels) == ["S00"] * 5


# ---------------------------------------------------------------------------
# friendly display names (DB-backed)
# ---------------------------------------------------------------------------


async def _seed_meeting(
    session,
    labels_and_durations: list[tuple[str, float]],
    *,
    speaker_names: dict[str, str] | None = None,
) -> str:
    meeting_id = str(uuid.uuid4())
    session.add(
        Meeting(
            id=meeting_id,
            title="Speaker test",
            status=MeetingStatus.READY,
            source=MeetingSource.UPLOAD,
            storage_path="x.wav",
        )
    )
    cursor = 0.0
    for label, duration in labels_and_durations:
        session.add(
            TranscriptSegment(
                meeting_id=meeting_id,
                speaker_label=label,
                start_time=cursor,
                end_time=cursor + duration,
                text="segment",
                speaker_name=(speaker_names or {}).get(label),
            )
        )
        cursor += duration + 0.5
    await session.commit()
    return meeting_id


async def _segment_names(meeting_id: str) -> dict[str, str]:
    factory = get_session_factory()
    async with factory() as session:
        rows = (
            await session.execute(
                select(TranscriptSegment).where(
                    TranscriptSegment.meeting_id == meeting_id
                )
            )
        ).scalars().all()
    return {r.speaker_label: r.speaker_name for r in rows}


async def test_auto_map_regular_upload_keeps_speaker_labels():
    """A regular upload (no participant roster) keeps SPEAKER_00-style
    labels — no guessed display names are stamped on speakers."""
    factory = get_session_factory()
    async with factory() as session:
        meeting_id = await _seed_meeting(session, [("SPEAKER_00", 10.0), ("SPEAKER_01", 5.0)])
    async with factory() as session:
        await auto_map_speakers_to_participants(session, meeting_id)
    names = await _segment_names(meeting_id)
    assert names["SPEAKER_00"] is None
    assert names["SPEAKER_01"] is None


async def test_auto_map_does_not_overwrite_manual_names():
    """A speaker already named (manually or via a roster) is untouched by
    the auto-map hook when no roster exists."""
    factory = get_session_factory()
    async with factory() as session:
        meeting_id = await _seed_meeting(
            session,
            [("SPEAKER_00", 10.0)],
            speaker_names={"SPEAKER_00": "Alice"},
        )
    async with factory() as session:
        await auto_map_speakers_to_participants(session, meeting_id)
    names = await _segment_names(meeting_id)
    assert names["SPEAKER_00"] == "Alice"


# ---------------------------------------------------------------------------
# search/chat chunks reuse the display name
# ---------------------------------------------------------------------------


def _chunk_seg(
    text: str,
    label: str,
    name: str | None,
    start: float,
    end: float,
    seg_id: str = "x",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=seg_id,
        speaker_label=label,
        speaker_name=name,
        start_time=start,
        end_time=end,
        text=text,
    )


def test_chunk_transcript_uses_display_name():
    """Search/chat citations should show the friendly name, not the raw
    SPEAKER_00 label, while grouping still keys on the raw label."""
    segs = [
        _chunk_seg("hello", "SPEAKER_00", "Preetham", 0.0, 2.0, "a"),
        _chunk_seg("world", "SPEAKER_00", "Preetham", 2.0, 4.0, "b"),
        _chunk_seg("hi", "SPEAKER_01", "Naveen", 4.0, 6.0, "c"),
    ]
    chunks = chunk_transcript(segs)
    assert [c["speaker_label"] for c in chunks] == ["Preetham", "Naveen"]


def test_chunk_transcript_falls_back_to_raw_label():
    """Segments without a display name keep the raw label in chunks."""
    segs = [_chunk_seg("hello", "SPEAKER_00", None, 0.0, 2.0, "a")]
    chunks = chunk_transcript(segs)
    assert chunks[0]["speaker_label"] == "SPEAKER_00"
